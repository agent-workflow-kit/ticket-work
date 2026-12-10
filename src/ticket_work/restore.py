"""The restore flow (docs/interface.md, Restore): undo a start whose agent never ran.

``StoreRestorer.restore(request)`` is the real ``Restorer`` of the seam in ``startseams``. It runs
from ``start`` (a failure after a write landed) and is the function the Repair step of ``sync``
(#31) and the job command (#30) call; its contract is the docstring of ``restore``.

Safety rules, in the order the code follows them:

1. Nothing is decided from stored step statuses. The flow reads the live ticket once and compares
   it with ``previous`` (what the ticket was before the start), ``started_status`` and ``intent``
   (what ticket-work's own writes changed). A value that is neither is somebody else's change: it
   is left alone and flagged (``restore_failed``); it is never reverted and never reverted to a
   stale value (the target of a revert is always a stored ``previous`` value, and the write is
   guarded by ``--if-status`` and ``--expect-plan``).
2. A compare that cannot be made (a transient lower failure, a field the live read marks
   ``incomplete``, an unknown write outcome that stays unknown) ends the call as ``deferred``:
   nothing is released, the item stays ``applying`` and the next ``restore`` (the Repair step)
   starts over. Only a definite answer (including "no such ticket") moves the flow on.
3. The claim is released only after the compare and the reverts, and the work item is stored
   ``failed`` only after the claim release was attempted. Every external write has an ``Attempt``.
   A crash between any two of these steps leaves the item ``applying``: a second call compares the
   live values again (every step first looks, so a landed revert is "nothing to do") and
   converges.
4. Lower output is never echoed: attention details come from the closed code list, audit reasons
   only when they fit the reason pattern, and the result carries codes, not messages.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from . import attention_store, outbox, statusmap, workstore
from .audit import Attempt, append_log
from .claims import Claims, ReleaseMode, mark_released
from .config import Config
from .exits import CallContext, LowerOutcome, Subject, map_lower
from .gateway import Gateway, LowerFailure, LowerResult
from .hook_payloads import WorkRef, build_payload
from .jobspec import ours, unique_key
from .leases import Lease
from .preconditions import part_incomplete
from .startseams import RestoreRequest, RestoreResult
from .statedir import StateError
from .store import Store
from .ticketops import (
    Plan,
    PlanError,
    account_id,
    first_ticket,
    parse_plan,
    previous_of,
    status_name,
)

RESTORABLE_PHASES: Final = frozenset({"applying", "starting"})
FIELDS: Final = "status,assignee,sprints"
FIELD_PARTS: Final = tuple(FIELDS.split(","))
TERMINAL_JOB_STATUSES: Final = frozenset({"done", "failed", "canceled"})
DECISION_ID_RE: Final = re.compile(r"[A-Za-z0-9._:@/-]{1,128}")
REASON_RE: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")
JOB_ID_RE: Final = re.compile(r"jb-[a-z2-7]{8}")  # an id from lower output goes into argv
MAX_DECISION_IDS: Final = 16
OWN_JOB_ENV: Final = "JOBSCTL_JOB_ID"

# Lower reasons of ticketctl that name a closed restore failure code.
_REASON_CODES: Final = {
    "no_such_transition": "no_such_transition",
    "sprint_closed": "sprint_closed",
    "precondition_failed": "status_moved",  # ``--if-status`` no longer matches
}


class _Defer(Exception):
    """A compare or a revert that cannot be finished now: the call ends ``deferred``."""


class _Stop(Exception):
    """A read that gave a permanent failure: the step ends ``step_failed`` (``step`` says which)."""

    def __init__(self, step: _Step) -> None:
        super().__init__("step_failed")
        self.step = step


@dataclass
class _Step:
    """The outcome of one step: ``code`` is a ``restore_failed`` code, or ``None`` for done or
    nothing to do. ``step`` (a closed name), ``lower_code`` and ``reason`` (both only when they
    fit the lower name pattern) go into the attention detail of a failed lower call. ``stale``:
    the write was refused as stale and the step must be compared again."""

    code: str | None = None
    step: str | None = None
    lower_code: str | None = None
    reason: str | None = None
    stale: bool = False

    def detail(self) -> dict[str, str]:
        out: dict[str, str] = {"code": str(self.code)}
        for key, value in (
            ("step", self.step),
            ("lower_code", self.lower_code),
            ("reason", self.reason),
        ):
            if value is not None:
                out[key] = value
        return out


def _failed(step: str, result: LowerResult | None = None, code: str = "step_failed") -> _Step:
    """A failed step; the lower code and reason come from ``result`` (already cut to the lower
    name pattern by the gateway; checked again here, they go into a stored detail)."""
    lower_code = reason = None
    if result is not None:
        lower = result.failure()
        lower_code = lower.lower_code if _is_name(lower.lower_code) else None
        reason = lower.reason if _is_name(lower.reason) else None
    return _Step(code, step=step, lower_code=lower_code, reason=reason)


def _is_name(value: object) -> bool:
    return isinstance(value, str) and REASON_RE.fullmatch(value) is not None


@dataclass
class _Context:
    item: sqlite3.Row
    request: RestoreRequest
    lease: Lease
    site: str
    key: str
    ids: list[str]
    board: Mapping[str, Any] | None


def _json(value: Any, fallback: Any) -> Any:
    try:
        return json.loads(value) if isinstance(value, str) else fallback
    except ValueError:
        return fallback


def enqueue_start_failed(
    conn: sqlite3.Connection,
    ref: WorkRef,
    *,
    reason: str,
    restore_state: str,
    state_dir: Path | None,
) -> None:
    """Enqueue ``post-start-failed`` in the transaction of the state change it reports (the
    ``dedupe_key`` is ``<work id>:start_failed:<next outbox sequence>``)."""
    seq = conn.execute(
        "SELECT COALESCE((SELECT seq FROM sqlite_sequence WHERE name = 'outbox'), 0) + 1"
    ).fetchone()[0]
    payload = build_payload(
        "post-start-failed",
        ref,
        reason=reason if REASON_RE.fullmatch(reason) else None,
        restore_state=restore_state,
        dedupe_key=f"{ref.work_id}:start_failed:{seq}",
    )
    outbox.enqueue(conn, "post-start-failed", payload, state_dir=state_dir)


def _change(plan: Plan, name: str) -> Mapping[str, Any] | None:
    """The one display change of ``plan`` named ``name`` (``None`` when absent or ambiguous)."""
    found = [c for c in plan.changes if c.get("name") == name]
    return found[0] if len(found) == 1 else None


def _account_of(value: Any) -> str | None:
    if isinstance(value, dict):
        value = value.get("account_id")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    return value if isinstance(value, str) and value else None


def _assign_is(plan: Plan, compared: str) -> bool:
    """The plan clears exactly the assignment the compare saw (``from`` the compared account,
    ``to`` nobody); a plan without that data is never applied."""
    change = _change(plan, "assignee")
    return (
        change is not None
        and "from" in change
        and "to" in change
        and change["to"] is None
        and _account_of(change["from"]) == compared
    )


def _sprint_ids(value: Any) -> frozenset[int] | None:
    """The sprint ids of one side of a ``sprints`` change (``"7: Name"``, ``7`` or ``{id}``)."""
    if not isinstance(value, list):
        return None
    ids: set[int] = set()
    for item in value:  # pyright: ignore[reportUnknownVariableType]
        if isinstance(item, dict):
            item = item.get("id")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if isinstance(item, str):
            head = item.partition(":")[0].strip()
            item = int(head) if head.isascii() and head.isdigit() else None
        if not isinstance(item, int) or isinstance(item, bool):
            return None
        ids.add(item)
    return frozenset(ids)


def _sprints_are(plan: Plan, old: Sequence[int], new: Sequence[int]) -> bool:
    """The plan moves the sprint set the compare saw (``old``) to ``new``; a plan without that
    data is never applied."""
    change = _change(plan, "sprints")
    if change is None:
        return False
    return _sprint_ids(change.get("from")) == frozenset(old) and _sprint_ids(
        change.get("to")
    ) == frozenset(new)


class StoreRestorer:
    """The real restorer: ticket compare and reverts, claim release, record and hook."""

    def __init__(
        self,
        *,
        config: Config,
        gateway: Gateway,
        store: Store,
        claims: Claims,
        state_dir: Path,
        own_job_id: str | None = None,
    ) -> None:
        self.config = config
        self.gateway = gateway
        self.store = store
        self.claims = claims
        self.state_dir = state_dir
        # the job that runs this restore (``_job``) is never canceled by it
        self.own_job_id = own_job_id if own_job_id is not None else os.environ.get(OWN_JOB_ENV)

    # --- the entry point ------------------------------------------------------------------------

    def restore(self, request: RestoreRequest) -> RestoreResult:
        """Undo the start of ``request.work_id`` by live values and end it ``failed``.

        Contract (what the Repair step, #31, and the job command, #30, rely on):

        * The caller holds the ticket lease of the work id (``request.lease``; the lease must be
          of kind ``ticket`` for this work id and still held: every store write verifies it) and
          has established that the agent never ran (Restore, condition (a)). A start that failed
          in its apply, and an item found ``applying`` (no job can run in that phase), qualify.
        * The item must be in phase ``applying`` or ``starting``. A ``failed`` item that this flow
          already finished (``restore_state`` ``done`` or ``failed``) returns that state without
          touching anything, so a repeated call is harmless; any other phase raises ``StateError``
          (``state_invalid``) before anything is changed.
        * ``request.release`` is the claim release mode for this restore (``decide(...)`` of the
          Claim release rules: plain for ticket-work's own crash, transient or retryable causes);
          ``ReleaseMode.NONE`` is refused with ``StateError`` (a restore always ends the claim).
          ``request.cause`` is one of ``apply_failed``, ``outcome_unknown``, ``partial``,
          ``job_key_taken``, ``enqueue_failed``, or ``repair`` (a crashed start found later).
          ``request.error`` is the error envelope body of the failure (``{}`` for ``repair``).
        * Returns ``done`` (every compare was clean or reverted), ``failed`` (a value was left
          because someone else changed it, or a step failed: ``restore_failed`` is set and
          ``RestoreResult.codes`` lists the codes) or ``deferred`` (a compare or a write could not
          be finished now: nothing was released, the item is still ``applying``, call again).
          ``done`` and ``failed`` leave the item ``failed`` with ``restore_state`` set, the open
          ``start`` pending records resolved, the claim released (``claim_released`` False when
          the release itself failed: ``cleanup.claim`` then stays ``held`` for the claim sweep),
          one ``post-start-failed`` event queued, and a ``restore`` log record.
        * Idempotent and crash-safe: every step compares the live value first, so a call after a
          crash at any point converges to the same end state. Lower failures never raise; a store
          failure raises ``StateError``.
        """
        lease = request.lease
        if lease is None or lease.kind != "ticket" or lease.key != request.work_id:
            raise StateError("state_invalid", "a restore needs the ticket lease of its work item")
        if request.release is ReleaseMode.NONE:
            raise StateError("state_invalid", "a restore releases the claim: its mode is not none")
        item = workstore.load_item(self.store.conn, request.work_id)
        if item is None:
            raise StateError("state_invalid", "the work item to restore does not exist")
        if item["phase"] == "failed" and item["restore_state"] in ("done", "failed"):
            return RestoreResult(str(item["restore_state"]))
        if item["phase"] not in RESTORABLE_PHASES:
            raise StateError("state_invalid", "the work item is not in a phase that is restored")
        try:
            return self._run(item, request, lease)
        except _Defer:
            return RestoreResult("deferred")

    # --- the flow -------------------------------------------------------------------------------

    def _run(self, item: sqlite3.Row, request: RestoreRequest, lease: Lease) -> RestoreResult:
        board = self.config.data["boards"].get(item["board"]) if item["board"] else None
        ctx = _Context(
            item=item,
            request=request,
            lease=lease,
            site=item["site"],
            key=item["key"],
            ids=self._decision_ids(item, request),
            board=board,
        )
        failed: list[_Step] = []
        job_step = self._cancel_jobs(ctx)  # step 0
        if job_step is not None:
            failed.append(job_step)
        if self._wants_undo(ctx):
            failed += self._undo(ctx)
        return self._finish(ctx, failed)

    def _wants_undo(self, ctx: _Context) -> bool:
        repo = ctx.item["repo"]
        return bool(self.config.effective("restore_on_failure", repo_id=repo))

    def _decision_ids(self, item: sqlite3.Row, request: RestoreRequest) -> list[str]:
        """The decision ids of the restore writes: the request's, the start's own (stored in the
        settings snapshot), and ``start-by:<actor>`` when no starter is named."""
        settings = _json(item["settings"], {})
        stored = settings.get("decision_ids") if isinstance(settings, dict) else None  # pyright: ignore[reportUnknownMemberType]
        merged: list[str] = []
        sources: list[Any] = [*request.decision_ids, *(stored if isinstance(stored, list) else [])]  # pyright: ignore[reportUnknownVariableType]
        for value in sources:
            if isinstance(value, str) and DECISION_ID_RE.fullmatch(value) and value not in merged:
                merged.append(value)
        if not any(v.startswith("start-by:") for v in merged):
            starter = f"start-by:{request.actor}"
            if DECISION_ID_RE.fullmatch(starter):
                merged.append(starter)
        return merged[:MAX_DECISION_IDS]

    # --- lower calls ----------------------------------------------------------------------------

    def _args(self, ctx: _Context, *args: str) -> list[str]:
        return [*args, "--actor", ctx.request.actor, *(f"--decision-id={d}" for d in ctx.ids)]

    def _read(self, tool: str, args: Sequence[str]) -> tuple[LowerResult, LowerOutcome]:
        """A read. A failure to run the tool at all is a deferral (nothing is known)."""
        try:
            result = self.gateway.call(tool, args, check=False)
        except LowerFailure as exc:
            raise _Defer from exc
        return result, map_lower(result, CallContext(subject=Subject.NAMED))

    # --- step 0: jobs ---------------------------------------------------------------------------

    def _cancel_jobs(self, ctx: _Context) -> _Step | None:
        """Cancel the non-terminal job of the item (never the job running this restore, never a
        job that does not carry the ``owner=ticket-work`` label). ``live`` or a transient failure
        to learn or cancel: defer (a runner may be active). A permanent failure of the lookup is a
        failed step (the ticket steps still run)."""
        if not self.config.data["jobs"]["enabled"]:
            return None
        stored = _json(ctx.item["job"], None)
        if isinstance(stored, dict) and stored.get("foreground") is True:  # pyright: ignore[reportUnknownMemberType]
            return None  # a foreground job is this process or dead: there is no queue job
        job_id = stored.get("id") if isinstance(stored, dict) else None  # pyright: ignore[reportUnknownMemberType]
        if isinstance(job_id, str) and JOB_ID_RE.fullmatch(job_id):
            args = ["show", job_id, "--json"]
        else:
            args = ["show", f"--unique-key={unique_key(ctx.request.work_id)}", "--json"]
        result, outcome = self._read("jobsctl", args)
        if result.exit_code == 10:
            return None  # no such job: nothing to cancel
        if not outcome.ok:
            if outcome.transient:
                raise _Defer  # the job's state is unknown for now
            return _failed("job", result)
        data = result.data if isinstance(result.data, dict) else {}
        found = data.get("id")
        if not isinstance(found, str) or not JOB_ID_RE.fullmatch(found):
            raise _Defer  # an id that is not one to pass on
        if found == self.own_job_id or data.get("status") in TERMINAL_JOB_STATUSES:
            return None
        if not ours(data):
            return None
        self._cancel(ctx, found)
        return None

    def _cancel(self, ctx: _Context, job_id: str) -> None:
        args = ["cancel", job_id, "--actor", ctx.request.actor]
        args += [f"--decision-id={d}" for d in ctx.ids] + ["--json"]
        result = self._send(ctx, args, "jobsctl", {"work_id": ctx.request.work_id})
        data = result.data if isinstance(result.data, dict) else {}
        refused = data.get("refused")
        if result.exit_code != 0 or (isinstance(refused, list) and refused):  # pyright: ignore[reportUnknownArgumentType]
            raise _Defer  # ``live`` (a runner is active) and every other refusal

    def _send(
        self,
        ctx: _Context,
        args: Sequence[str],
        tool: str,
        inputs: Mapping[str, object],
    ) -> LowerResult:
        """One audited write; a lower failure that may have sent it is a deferral."""
        try:
            attempt = Attempt.begin(
                self.state_dir,
                actor=ctx.request.actor,
                decision_id=list(ctx.ids),
                target=ctx.request.work_id,
                action="restore",
                inputs=inputs,
            )
        except StateError as exc:
            raise _Defer from exc  # nothing was sent: the write must not go out unaudited
        try:
            result = self.gateway.call(tool, args, attempt=attempt, check=False)
        except LowerFailure as exc:
            self._finish_attempt(
                attempt, "unknown" if exc.transient else "failed", None if exc.transient else False
            )
            raise _Defer from exc
        if result.exit_code == 0:
            data = result.data if isinstance(result.data, dict) else {}
            unchanged = data.get("result") == "unchanged" or data.get("changed") is False  # pyright: ignore[reportUnknownMemberType]
            self._finish_attempt(attempt, "ok", not unchanged)
            return result
        lower = result.failure()
        if result.exit_code == 12 and lower.lower_code == "outcome_unknown":
            self._finish_attempt(attempt, "unknown", None)
        elif result.exit_code == 12 and lower.lower_code == "partial":
            self._finish_attempt(attempt, "partial", True)
        else:
            reason = lower.reason or lower.lower_code
            self._finish_attempt(
                attempt,
                "failed",
                False,
                reason if isinstance(reason, str) and REASON_RE.fullmatch(reason) else None,
            )
        return result

    @staticmethod
    def _finish_attempt(
        attempt: Attempt, result: str, changed: bool | None, reason: str | None = None
    ) -> None:
        try:
            attempt.finish(result, changed=changed, reason=reason)
        except StateError:
            pass  # a failed finish is a warning: the write stands

    # --- the live read and the three steps ------------------------------------------------------

    def _undo(self, ctx: _Context) -> list[_Step]:
        """Steps 1 to 3 against the live ticket. Returns the failed steps, in step order (the
        first one is the attention detail)."""
        item = ctx.item
        previous = _json(item["previous"], {})
        intent = _json(item["intent"], {})
        started_status = item["started_status"]
        want_status = bool(started_status)
        want_assign = isinstance(intent, dict) and intent.get("assign") is True  # pyright: ignore[reportUnknownMemberType]
        sprint_id = intent.get("sprint_id") if isinstance(intent, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        want_sprint = isinstance(sprint_id, int) and not isinstance(sprint_id, bool)
        if not (want_status or want_assign or want_sprint):
            return []  # the start changed nothing the ticket shows
        if ctx.board is None:
            return [_Step("step_failed", step="config")]  # the board left the config: look
        if not self._has_started_rule(ctx):
            return []  # a board with no ``started.to``: steps 1 to 3 are skipped
        try:
            ticket = self._live(ctx)
        except _Stop as stop:
            return [stop.step]
        if ticket is None:
            return [_Step("step_failed", step="read")]  # the ticket is gone or hidden
        failed: list[_Step] = []
        if want_status:
            step, ticket = self._compared(
                ctx, ticket, lambda t: self._status_step(ctx, t, previous, str(started_status))
            )
            if step.code is not None:
                failed.append(step)
            if step.code == "status_moved":
                return failed  # the ticket was moved by someone else: leave assignment and sprint
        if want_assign:
            step, ticket = self._compared(ctx, ticket, lambda t: self._assign_step(ctx, t))
            if step.code is not None:
                failed.append(step)
        if want_sprint:
            step, ticket = self._compared(
                ctx,
                ticket,
                lambda t: self._sprint_step(ctx, t, previous, int(sprint_id)),  # pyright: ignore[reportArgumentType]
            )
            if step.code is not None:
                failed.append(step)
        return failed

    def _compared(
        self, ctx: _Context, ticket: dict[str, Any], run: Callable[[dict[str, Any]], _Step]
    ) -> tuple[_Step, dict[str, Any]]:
        """Run one step against ``ticket``. A write refused as stale means the ticket changed
        after the plan: the live ticket is read and the whole compare made again, once; a plan is
        never applied to a ticket that was not compared. Returns the step and the ticket it was
        last compared against, which the later steps compare against in turn."""
        step = run(ticket)
        if not step.stale:
            return step, ticket
        try:
            fresh = self._live(ctx)
        except _Stop as stop:
            return stop.step, ticket
        if fresh is None:
            return _Step("step_failed", step="read"), ticket
        step = run(fresh)
        if step.stale:
            return _Step("step_failed", step=step.step), fresh
        return step, fresh

    def _has_started_rule(self, ctx: _Context) -> bool:
        board = ctx.board
        if board is None:
            return False
        smap = statusmap.status_map_from_config(
            str(ctx.item["board"]),
            board.get("status_map") or {},
            self.config.data["defaults"]["confirm"],
        )
        rule = smap.rules.get("started")
        return rule is not None and bool(rule.to)

    def _live(self, ctx: _Context) -> dict[str, Any] | None:
        """The live ticket (``None`` when it is gone or hidden). A transient failure or anything
        unclear defers; a permanent failure of the read stops the step (``_Stop``)."""
        result, outcome = self._read(
            "ticketctl", ["get", ctx.key, "--site", ctx.site, "--fields", FIELDS, "--json"]
        )
        if result.exit_code == 10:
            return None
        if not outcome.ok:
            if outcome.transient:
                raise _Defer  # compare later
            raise _Stop(_failed("read", result))
        ticket = first_ticket(result.data)
        if ticket is None:
            raise _Defer
        raw = ticket.get("incomplete")
        unreadable = not isinstance(raw, list) or not all(isinstance(i, str) for i in raw)  # pyright: ignore[reportUnknownVariableType]
        names = frozenset(i for i in (raw if isinstance(raw, list) else []) if isinstance(i, str))  # pyright: ignore[reportUnknownVariableType]
        if any(part_incomplete(names, unreadable, part) for part in FIELD_PARTS):
            raise _Defer  # a field of the compare could not be read
        return ticket

    def _plan_and_apply(
        self,
        ctx: _Context,
        args: Sequence[str],
        *,
        step: str,
        expected: Callable[[Plan], bool],
        live_status: str | None = None,
    ) -> _Step:
        """Plan (``--dry-run``), check the plan is the one revert this step means, then apply it
        (``--yes --expect-plan``) under an attempt. A stale answer ends the pass (the caller
        compares again); an unknown outcome is re-sent once with the same plan (a landed write
        answers ``unchanged``)."""
        plan_result, outcome = self._read(
            "ticketctl", [*self._args(ctx, *args), "--dry-run", "--json"]
        )
        if not outcome.ok:
            return self._failed_step(plan_result, outcome, step)
        try:
            plan = parse_plan(plan_result.data, live_status=live_status)
        except PlanError:
            return _Step("step_failed", step=step)
        if plan.empty:
            return _Step()  # nothing to do
        if not expected(plan):
            return _Step("step_failed", step=step)  # not the revert that was asked for
        apply_args = [
            *self._args(ctx, *args),
            "--yes",
            f"--expect-plan={plan.sha256}",
            "--json",
        ]
        inputs = {"work_id": ctx.request.work_id, "plan_sha256": plan.sha256}
        result = self._send(ctx, apply_args, "ticketctl", inputs)
        if self._unknown(result):
            result = self._send(ctx, apply_args, "ticketctl", inputs)
            if self._unknown(result):
                raise _Defer  # it may have landed: compare again at the next call
        if result.exit_code == 0:
            return _Step()
        if self._stale(result):
            return _Step(step=step, stale=True)
        return self._failed_step(
            result, map_lower(result, CallContext(subject=Subject.NAMED)), step
        )

    @staticmethod
    def _unknown(result: LowerResult) -> bool:
        return result.exit_code == 12 and result.failure().lower_code == "outcome_unknown"

    @staticmethod
    def _stale(result: LowerResult) -> bool:
        if result.exit_code != 20:
            return False
        lower = result.failure()
        return "stale_ticket" in (lower.reason, lower.lower_code)

    def _failed_step(self, result: LowerResult, outcome: LowerOutcome, step: str) -> _Step:
        """The failure of a plan or a write: a transient failure is deferred; a closed reason maps
        to its code; anything else is ``step_failed`` (the flow never guesses another route)."""
        if outcome.transient:
            raise _Defer
        reason = result.failure().reason
        return _failed(step, result, _REASON_CODES.get(reason or "", "step_failed"))

    # --- step 1: status -------------------------------------------------------------------------

    def _status_step(
        self, ctx: _Context, ticket: Mapping[str, Any], previous: Any, started: str
    ) -> _Step:
        live = status_name(ticket)
        before = previous.get("status") if isinstance(previous, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if live is None:
            raise _Defer
        if live == before:
            return _Step()
        if live != started:
            return _Step("status_moved")
        if not isinstance(before, str) or not before:
            return _Step("step_failed", step="status")  # nothing safe to go back to
        return self._plan_and_apply(
            ctx,
            ["transition", ctx.key, "--site", ctx.site, f"--to={before}", f"--if-status={started}"],
            step="status",
            expected=lambda p: (
                p.action == "transition"
                and p.kinds == ("transition",)
                and p.target_status == before
            ),
            live_status=started,
        )

    # --- step 2: assignment ---------------------------------------------------------------------

    def _me(self, ctx: _Context) -> str:
        """The account of the user, read fresh (``whoami --refresh``): a cached account must not
        decide whose assignment is cleared."""
        result, outcome = self._read(
            "ticketctl", ["whoami", "--site", ctx.site, "--refresh", "--json"]
        )
        if not outcome.ok:
            if outcome.transient:
                raise _Defer
            raise _Stop(_failed("assign", result))
        data = result.data if isinstance(result.data, dict) else {}
        value = data.get("account_id")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if not isinstance(value, str) or not value:
            raise _Defer  # who "we" are is unknown: nothing can be undone safely
        return value

    def _assign_step(self, ctx: _Context, ticket: Mapping[str, Any]) -> _Step:
        assignee = ticket.get("assignee")
        if assignee is None:
            return _Step()
        live = account_id(assignee)
        if live is None:
            return _Step("assignee_changed")
        try:
            me = self._me(ctx)
        except _Stop as stop:
            return stop.step
        if live != me:
            return _Step("assignee_changed")
        return self._plan_and_apply(
            ctx,
            ["update", ctx.key, "--site", ctx.site, "--assign", "none"],
            step="assign",
            expected=lambda p: (
                p.action == "update" and p.kinds == ("assign",) and _assign_is(p, live)
            ),
        )

    # --- step 3: sprint -------------------------------------------------------------------------

    def _sprint_step(
        self, ctx: _Context, ticket: Mapping[str, Any], previous: Any, sprint_id: int
    ) -> _Step:
        raw = previous.get("sprint_ids") if isinstance(previous, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        before = [i for i in (raw if isinstance(raw, list) else []) if isinstance(i, int)]  # pyright: ignore[reportUnknownVariableType]
        live = previous_of(ticket)["sprint_ids"]
        if sorted(live) == sorted(before):
            return _Step()
        if live != [sprint_id]:
            return _Step("sprints_changed")
        if len(before) > 1:
            return _Step("sprints_unrestorable")
        sprint_board = (ctx.board or {}).get("sprint_board")
        board_args = ["--board", str(sprint_board)] if sprint_board else []
        if not before:
            return self._plan_and_apply(
                ctx,
                ["sprint", "remove", ctx.key, "--site", ctx.site, *board_args],
                step="sprint",
                expected=lambda p: (
                    p.action == "sprint_remove"
                    and p.kinds == ("sprint_remove",)
                    and _sprints_are(p, [sprint_id], [])
                ),
            )
        return self._plan_and_apply(
            ctx,
            ["sprint", "add", ctx.key, "--site", ctx.site, *board_args, f"--sprint={before[0]}"],
            step="sprint",
            expected=lambda p: (
                p.action == "sprint_add"
                and p.kinds == ("sprint_add",)
                and p.sprint_id == before[0]
                and _sprints_are(p, [sprint_id], [before[0]])
            ),
        )

    # --- step 4: release and record -------------------------------------------------------------

    def _finish(self, ctx: _Context, failed: list[_Step]) -> RestoreResult:
        """Release the claim, then store the item ``failed`` with the attention, the resolved
        records and the hook, in one transaction. The release comes last because everything
        before it is a compare or a revert that a rerun can redo; after it the claim is gone."""
        item = ctx.item
        codes = [str(step.code) for step in failed]
        released = True
        if item["cleanup_claim"] == "held":
            released = self.claims.release(
                ctx.site, ctx.key, ctx.request.release, work_id=ctx.request.work_id
            ).gone
        state = "failed" if codes else "done"
        error = ctx.request.error
        raw_reason = error.get("reason") or error.get("code") or ctx.request.cause
        reason = raw_reason if isinstance(raw_reason, str) else ctx.request.cause
        with self.store.transaction(ctx.lease) as conn:
            current = workstore.load_item(conn, ctx.request.work_id)
            if current is None or current["phase"] not in RESTORABLE_PHASES:
                raise StateError("state_invalid", "the work item changed while it was restored")
            if released and item["cleanup_claim"] == "held":
                mark_released(conn, ctx.request.work_id)
            # a resume answer stored for a job that will never run is dropped with the job
            workstore.update_item(
                conn,
                ctx.request.work_id,
                phase="failed",
                restore_state=state,
                pending_answer=None,
            )
            if codes:
                attention_store.set_attention(
                    conn,
                    ctx.request.work_id,
                    "restore_failed",
                    failed[0].detail(),
                    actor=ctx.request.actor,
                    state_dir=self.state_dir,
                )
            stamp = workstore.now_ts()
            for pending_id in workstore.open_pending_ids(conn, ctx.request.work_id, "start"):
                workstore.update_pending(conn, pending_id, status="rejected", resolved=stamp)
            ref = WorkRef(
                work_id=ctx.request.work_id,
                repo=str(item["repo"]),
                board=str(item["board"]),
                site=ctx.site,
                key=ctx.key,
                phase="failed",
                actor=ctx.request.actor,
                decision_ids=list(ctx.ids),
            )
            enqueue_start_failed(
                conn, ref, reason=reason, restore_state=state, state_dir=self.state_dir
            )
        append_log(
            self.state_dir,
            {
                "event": "restore",
                "actor": ctx.request.actor,
                "decision_ids": list(ctx.ids),
                "work_id": ctx.request.work_id,
                "restore_state": state,
            },
        )
        return RestoreResult(state, codes=tuple(codes), claim_released=released)
