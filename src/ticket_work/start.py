"""The start order (docs/interface.md, Start order, Apply outcomes, Claim release rules, Re-adopt
and restart) for one candidate ticket.

``Start.run`` runs steps 0 to 12 for ``start KEY`` (and, with ``auto``, for the one candidate that
``next --claim`` hands out). The pieces are public so the issues that own the rest of Stage 3 reuse
them instead of copying them:

* ``Start.evaluate(candidate)``: steps 3 to 6 (read, resolve, preconditions, plan) against live
  data. ``confirm`` (#26) re-runs it for a stored pending start.
* ``Start.apply(prepared, candidate, pending_id=...)``: steps 9 to 12 (record intent, apply,
  enqueue). ``confirm`` calls it after its own checks; ``pending_id`` marks that record
  ``confirmed`` in the step-9 transaction.
* ``Failure.decision`` (the Claim release decision of the refusal that ended a candidate) tells
  the ``--auto`` scan loop (#28) whether the key goes on the refused-key list and whether the run
  ends; ``Start.gate`` is step 1.

The seams to later issues are in ``startseams`` (confirmation matrix #25, restore #27, foreground
path #29). Nothing here prints: ``run`` returns a ``StartOutput`` or raises ``Failure``, and the
CLI prints and then calls ``after_print`` (outbox delivery, lease release).
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, NoReturn

from . import (
    attention_store,
    beforeconfirm,
    boards,
    bundle,
    durations,
    keys,
    outbox,
    preconditions,
    prompt,
    statusmap,
    workstore,
)
from . import pending as pending_module
from .audit import Attempt
from .claims import (
    SITE_RE,
    ClaimError,
    ClaimResult,
    Claims,
    Decision,
    Outcome,
    ReleaseMode,
    decide,
    held_work_ids,
    mark_released,
    refused_query,
    store_claim,
)
from .config import Config, ConfigError
from .confirm import TtyConfirmation
from .exits import CallContext, LowerOutcome, Subject, map_lower
from .gateway import Gateway, LowerFailure, LowerResult
from .hook_payloads import WorkRef, build_payload
from .hooks import Hooks, PreResult
from .jobspec import JobSpec, JobSpecError, build_spec, job_matches, ours
from .leases import Lease, Leases
from .readside import CommandError, find_work_ids, parse_typed_key
from .readside import work_item as render_work_item
from .restore import StoreRestorer, enqueue_start_failed
from .sanitize import sanitize_text
from .startseams import (
    BasicConfirmation,
    ConfirmationPolicy,
    ConfirmRequest,
    DeferredRestore,
    ForegroundRunner,
    Restorer,
    RestoreRequest,
    Verdict,
    matrix_row,
)
from .statedir import StateError
from .store import Store
from .ticketops import (
    TICKET_FIELDS,
    Plan,
    PlanError,
    account_id,
    canonical_key,
    display_changes,
    epic_key,
    event_key_of,
    first_ticket,
    issue_type,
    labels_of,
    launch_hash,
    parse_plan,
    previous_of,
    prompt_bytes,
    status_name,
    step_entries,
)

LEASE_WAIT_SECONDS: Final = 30.0
SANDBOX_LEVELS: Final = ("off", "preferred", "required")
SKILL_RE: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")
# The phase hint of an ``already_started`` refusal (Start order step 2).
PHASE_HINTS: Final = {
    "pending": "confirm",
    "applying": "sync",
    "starting": "resume",
    "working": "resume",
    "in_review": "resume",
}
ACTIVE_ITEM_PHASES: Final = frozenset({"pending", "applying", "starting", "working", "in_review"})
# A holder for a dry run that has no store yet (it stores nothing, not even a store id).
DRY_RUN_STORE_ID: Final = "a" * 26
# ticketctl warning codes that are also start result warnings (schemas/defs.json ``warning``).
PASS_THROUGH_WARNINGS: Final = frozenset({"assign_skipped", "label_skipped", "lookup_incomplete"})


# --- results and failures -----------------------------------------------------------------------


@dataclass
class StartOutput:
    """What a start printed: ``exit_code`` (0, 13, 22, or a foreground job's), the ``--json``
    object, the text lines and what to do after printing."""

    exit_code: int
    data: dict[str, Any]
    lines: list[str]
    after_print: Callable[[], None] = lambda: None


class Failure(CommandError):
    """A refusal or failure of a start: the exit code and the whole error envelope body.

    ``transient`` and ``retryable`` are the lower error's retry class (they decide the claim
    release); ``decision`` is the Claim release decision made for it (set by ``Start``);
    ``after_print`` delivers the outbox rows the failing path wrote."""

    def __init__(
        self,
        exit_code: int,
        body: Mapping[str, Any],
        *,
        transient: bool = False,
        retryable: bool = False,
    ) -> None:
        super().__init__(
            exit_code,
            str(body["code"]),
            str(body["message"]),
            reason=body.get("reason"),
            details=dict(body.get("details") or {}),
        )
        self.body: dict[str, Any] = dict(body)
        self.transient = transient
        self.retryable = retryable
        self.decision: Decision | None = None
        self.after_print: Callable[[], None] = lambda: None

    @classmethod
    def own(
        cls,
        exit_code: int,
        code: str,
        message: str,
        *,
        reason: str | None = None,
        details: Mapping[str, Any] | None = None,
        tool: str | None = None,
        hook: str | None = None,
        hook_stderr: str | None = None,
        decision_ids: Sequence[str] = (),
        transient: bool = False,
    ) -> Failure:
        body = {
            "code": code,
            "message": sanitize_text(message, limit=1024),
            "reason": reason,
            "details": dict(details or {}),
            "tool": tool,
            "lower_code": None,
            "lower_error": None,
            "hook": hook,
            "hook_stderr": hook_stderr,
            "decision_ids": list(decision_ids),
        }
        return cls(exit_code, body, transient=transient)

    @classmethod
    def from_outcome(cls, outcome: LowerOutcome) -> Failure:
        if outcome.error is None:
            raise ValueError(f"{outcome.kind} is not an error exit")
        error = dict(outcome.error)
        lower = error.get("lower_error")
        retryable = isinstance(lower, dict) and lower.get("retryable") is True  # pyright: ignore[reportUnknownMemberType]
        return cls(outcome.exit_code, error, transient=outcome.transient, retryable=retryable)

    @classmethod
    def from_lower(cls, exc: LowerFailure) -> Failure:
        return cls(exc.exit_code, exc.envelope()["error"], transient=exc.transient)

    @property
    def permanent(self) -> bool:
        return not (self.transient or self.retryable)


def _shown(value: Any) -> str | None:
    """An id from a sibling's answer, as it may appear in an error: sanitized and capped."""
    return sanitize_text(value, limit=256) if isinstance(value, str) else None


def _not_implemented(what: str, issue: int) -> Failure:
    return Failure.own(
        1,
        "internal",
        f"{what} is not implemented yet",
        reason="not_implemented",
        details={"todo": f"#{issue}"},
    )


# --- the invocation -----------------------------------------------------------------------------


@dataclass(frozen=True)
class StartRequest:
    """The arguments of one ``start`` (``Commands``)."""

    key: str | None = None
    auto: bool = False
    board: str | None = None
    skill: str | None = None
    mode: str | None = None
    sandbox: str | None = None
    dry_run: bool = False
    yes: bool = False
    config_path: str | None = None
    # the ``--auto`` scan loop (``autoscan``) sets these for each candidate it asks for: the keys
    # this run already refused, and whether it already applied the gate (step 1) once
    refused_keys: tuple[str, ...] = ()
    gated: bool = False


@dataclass
class Services:
    """Everything a start uses besides its arguments; tests replace any of it.

    ``store``, ``leases`` and ``claims`` are ``None`` only for a dry run without a ``state.db``
    (nothing is created for it)."""

    config: Config
    gateway: Gateway
    hooks: Hooks
    actor: str
    tty: bool
    state_dir: Path
    store: Store | None = None
    leases: Leases | None = None
    claims: Claims | None = None
    decision_ids: list[str] = field(default_factory=lambda: [])
    executable: Sequence[str] = ()
    confirmation: ConfirmationPolicy = field(default_factory=BasicConfirmation)
    restorer: Restorer = field(default_factory=DeferredRestore)
    foreground: ForegroundRunner | None = None

    @property
    def human(self) -> bool:
        return self.actor.startswith("human:")


@dataclass(frozen=True)
class PendingOrigin:
    """What a confirmed pending start keeps of the original start (Pending confirmations): the
    ``unattended`` flag and the starter's ``actor`` come from the record, never from the
    confirmer; the confirmer's actor still signs the writes."""

    actor: str
    unattended: bool
    hint: str | None = None


@dataclass
class Candidate:
    """A claimed ticket (steps 0 to 2). ``claim`` is ticket-queue's claim object verbatim and
    ``renewed`` its ``renewed`` flag; ``item`` is the stored work item when there is one;
    ``restart`` says the item is ``stopped`` or ``failed``."""

    site: str
    key: str  # the canonical key as claimed (what ticket-queue calls take)
    work_id: str
    claim: dict[str, Any] | None
    renewed: bool | None
    item: sqlite3.Row | None
    restart: bool
    requested_keys: list[str] = field(default_factory=lambda: [])


@dataclass
class Write:
    """One planned ticketctl write: its dry-run ``plan`` and the arguments of the call."""

    name: str  # "transition" or "sprint"
    action: str  # the audit action: transition or sprint_add
    args: list[str]
    plan: Plan


@dataclass
class Prepared:
    """The outcome of steps 3 to 6: everything the later steps and a pending record need."""

    cand: Candidate
    key: str  # canonical ticket key as read
    requested_keys: list[str]
    board_name: str
    board: Mapping[str, Any]
    title: str
    repo: str
    base: str
    branch: str
    mode: str
    skill: str
    sandbox: str
    unattended: bool
    setting_sources: list[str]
    settings: dict[str, Any]
    rule: statusmap.Rule
    live_status: str
    previous: dict[str, Any]
    intent: dict[str, Any]
    started_status: str | None
    start_assignee: str | None
    ticket: dict[str, Any]
    plans: dict[str, Plan | None]
    writes: list[Write]
    plan_hashes: dict[str, str]
    launch_sha256: str
    reporter_account_id: str | None
    reporter_display_name: str | None
    reporter_trusted: bool
    queue_full: bool
    warnings: list[dict[str, str]] = field(default_factory=lambda: [])

    @property
    def empty(self) -> bool:
        return not self.writes

    @property
    def changes(self) -> list[dict[str, Any]]:
        return [c for w in self.writes for c in display_changes(w.plan)]


@dataclass
class _Run:
    """What one apply keeps: the run token and the display step list."""

    token: str
    steps: list[dict[str, str]]


@dataclass
class _WriteOutcome:
    """The class of one ticketctl write's answer (``done``, ``stale``, ``unknown``, ``partial``,
    ``escalated``, ``vetoed``, ``refused``, ``failed`` or ``audit_failed``: the audit record could
    not be written, so nothing was sent). ``attempt_id`` is ``None`` when no attempt was begun."""

    kind: str
    attempt_id: str | None
    status: str | None = None
    failure: Failure | None = None
    outcome: LowerOutcome | None = None
    warnings: list[str] = field(default_factory=lambda: [])


# --- the start order ----------------------------------------------------------------------------


def guarded_foreground(step: Callable[[], None]) -> None:
    """A step before the foreground run: store and command errors keep their own envelope;
    any other exception is an internal error that does not quote its text."""
    try:
        step()
    except (CommandError, StateError, ConfigError):
        raise
    except Exception as exc:
        raise Failure.own(
            1,
            "internal",
            "the foreground start failed unexpectedly",
            reason="foreground_failed",
        ) from exc


def foreground_code(runner: ForegroundRunner, work_id: str) -> int:
    """The job's exit code. An interrupt that reaches here is exit 130; a ``Failure`` or a
    store error keeps its own exit and envelope; any other exception is an internal error
    that does not quote its text; a value that is no process exit status (0 to 255, not a
    bool) is an internal error too, never passed on as the start's exit code."""
    try:
        code = runner.run(work_id)
    except KeyboardInterrupt:
        return 130
    except CommandError as err:
        status: Any = err.exit_code
        if isinstance(status, bool) or not isinstance(status, int) or not 1 <= status <= 255:  # pyright: ignore[reportUnnecessaryIsInstance]
            raise Failure.own(
                1,
                "internal",
                "the foreground job failed with no valid exit status",
                reason="foreground_exit",
            ) from err
        raise
    except (StateError, ConfigError):
        raise
    except Exception as exc:
        raise Failure.own(
            1,
            "internal",
            "the foreground job failed unexpectedly",
            reason="foreground_failed",
        ) from exc
    if isinstance(code, bool) or not isinstance(code, int) or not 0 <= code <= 255:  # pyright: ignore[reportUnnecessaryIsInstance]
        raise Failure.own(
            1,
            "internal",
            "the foreground job returned no valid exit status",
            reason="foreground_exit",
        )
    return code


class Start:
    def __init__(self, services: Services, request: StartRequest) -> None:
        self.svc = services
        self.req = request
        self.cfg = services.config
        self.data = services.config.data
        self.lease: Lease | None = None
        self.decision_ids: list[str] = list(services.decision_ids)
        self._me: dict[str, str | None] = {}
        self._prompted = False
        # set by ``confirm`` (pendingcmd.py): the record this start continues, and the
        # ``pre-`` hooks it skips (the one that escalated is not asked again)
        self.origin: PendingOrigin | None = None
        self.skip_hooks: frozenset[str] = frozenset()
        # the claimed ticket of this start, set as soon as a claim is known (the scan loop reads
        # its key; a signal releases it)
        self.candidate: Candidate | None = None
        # set when the delivery before a foreground run failed: the failure envelope is already
        # decided, so ``_finish`` must not deliver (and fail) a second time
        self._delivery_failed = False

    # --- driver ---------------------------------------------------------------------------------

    def run(self) -> StartOutput:
        """Steps 0 to 12. Raises ``Failure`` for every refusal and failure."""
        try:
            output = self._run()
        except Failure as exc:
            exc.after_print = self._finish
            raise
        except BaseException as exc:
            try:
                if self.req.auto and self._releases_unstored(exc):
                    self._release_unstored()
            finally:
                self._drop_lease()
            raise
        output.after_print = self._finish
        return output

    @staticmethod
    def _releases_unstored(exc: BaseException) -> bool:
        """Whether ``exc`` (not a ``Failure``) gives up the claim of an ``--auto`` start: a signal
        (``SystemExit`` from the SIGTERM and SIGHUP handler, or an interrupt) or any other
        exception (a store error, say), except a busy ticket lease, whose holder is working the
        claim."""
        if isinstance(exc, StateError) and exc.reason == "busy":
            return False
        return True

    def _release_unstored(self) -> None:
        """An ``--auto`` start ended with a signal or an unexpected exception after its claim:
        release the claim plainly unless a work item holds it (the claim then belongs to the
        item, whose phase says what happens next). Best effort: a second signal or a failing
        release leaves an orphan claim for the orphan sweep."""
        cand = self.candidate
        conn = self._read_conn()
        if cand is None or conn is None or self.req.dry_run:
            return
        try:
            held = held_work_ids(conn)
            if cand.work_id in held or f"{cand.site}:{cand.key.upper()}" in held:
                return
            self._release(cand, Outcome.TRANSIENT_BEFORE_APPLY)
        except Exception:  # noqa: BLE001 - the signal's own exit goes on; the sweep owns the rest
            pass

    def _finish(self) -> None:
        """After printing: deliver the outbox rows this start wrote (with the lease still held,
        if it is), then release the lease."""
        try:
            if self.svc.store is not None and not self.req.dry_run and not self._delivery_failed:
                held = [self.lease] if self.lease is not None else []
                outbox.deliver(self.svc.store, self.svc.hooks, *held)
        finally:
            self._drop_lease()

    def _drop_lease(self) -> None:
        lease, self.lease = self.lease, None
        if lease is not None:
            lease.release()

    def _run(self) -> StartOutput:
        self._check_request()
        if self.req.auto and not self.req.gated:
            gated = self.gate()
            if gated is not None:
                return gated
        if self.req.dry_run:
            return self._dry_run()
        cand = self._claim_candidate()
        if isinstance(cand, StartOutput):
            return cand
        prep = self._evaluate_releasing(cand)
        return self._decide_and_apply(prep, cand)

    # --- request checks -------------------------------------------------------------------------

    def _check_request(self) -> None:
        req = self.req
        if req.sandbox is not None and req.sandbox not in SANDBOX_LEVELS:
            raise Failure.own(
                2,
                "invalid_argument",
                f"--sandbox must be one of {', '.join(SANDBOX_LEVELS)}",
                reason="invalid_argument",
            )
        if req.skill is not None and SKILL_RE.fullmatch(req.skill) is None:
            raise Failure.own(
                2, "invalid_argument", "--skill is not a skill name", reason="invalid_argument"
            )
        if req.auto and req.key is not None:
            raise Failure.own(
                2, "invalid_argument", "start --auto takes no KEY", reason="invalid_combination"
            )
        if req.auto and req.yes:
            raise Failure.own(
                2, "invalid_argument", "start --auto takes no --yes", reason="invalid_combination"
            )
        if req.auto and not self.data["jobs"]["enabled"]:
            raise Failure.own(
                2,
                "invalid_argument",
                "start --auto needs jobs.enabled: true",
                reason="invalid_combination",
            )
        if req.board is not None and req.board not in self.data["boards"]:
            raise Failure.own(
                2,
                "invalid_argument",
                "--board is not a configured board",
                reason="invalid_combination",
            )
        if not self.data["jobs"]["enabled"]:
            if not self.svc.human:
                raise Failure.own(
                    2,
                    "invalid_argument",
                    "a start without jobs runs in the foreground and needs a human actor",
                    reason="invalid_combination",
                )
            # the CLI installs ``job.ForegroundJob``; a ``Services`` built by hand has no runner
            # and refuses before anything is changed
            if not req.dry_run and self.svc.foreground is None:
                raise _not_implemented("the foreground start (jobs.enabled: false)", 30)

    # --- lower calls ----------------------------------------------------------------------------

    def _call(
        self,
        tool: str,
        args: Sequence[str],
        *,
        subject: Subject = Subject.NAMED,
        typed_key: bool = False,
        attempt: Attempt | None = None,
        unaudited_locate: bool = False,
    ) -> tuple[LowerResult, LowerOutcome]:
        try:
            result = self.svc.gateway.call(
                tool,
                args,
                attempt=attempt,
                check=False,
                unaudited_locate=unaudited_locate,
            )
        except LowerFailure as exc:
            raise Failure.from_lower(exc) from exc
        return result, map_lower(result, CallContext(subject=subject, typed_key=typed_key))

    def _read(
        self, tool: str, args: Sequence[str], *, subject: Subject = Subject.NAMED
    ) -> dict[str, Any]:
        """A read that must answer with an object on exit 0; anything else is a failure."""
        result, outcome = self._call(tool, args, subject=subject)
        if not outcome.ok:
            raise Failure.from_outcome(outcome)
        try:
            return result.require_object()
        except LowerFailure as exc:
            raise Failure.from_lower(exc) from exc

    # --- step 0: the key ------------------------------------------------------------------------

    def _board_for_site(self, site: str) -> tuple[str, Mapping[str, Any]]:
        for name, board in self.data["boards"].items():
            if board["site"] == site:
                return name, board
        raise Failure.own(
            20,
            "refused",
            "no board is configured for the site of this key",
            reason="unmapped",
            details={"why": "no_board"},
        )

    def _read_conn(self) -> sqlite3.Connection | None:
        return self.svc.store.conn if self.svc.store is not None else None

    def _resolve_key(self) -> tuple[str, str, str]:
        """Step 0: ``(site, canonical key, work id)`` of the typed key."""
        typed = self.req.key
        assert typed is not None
        site_typed, key = parse_typed_key(typed)
        conn = self._read_conn()
        found = find_work_ids(conn, typed) if conn is not None else []
        if len(found) > 1:
            raise Failure.own(
                21,
                "ambiguous_key",
                "the key matches several work items; name the site (site:KEY)",
                details={"candidates": found},
            )
        if found:
            assert conn is not None
            work_id = found[0]
            site = conn.execute("SELECT site FROM work_items WHERE id = ?", (work_id,)).fetchone()[
                0
            ]
            self._check_board_flag(site)
            return site, work_id[len(site) + 1 :], work_id
        if site_typed is not None:
            site = site_typed
        else:
            result, outcome = self._call(
                "ticketctl", ["sites", "resolve", key, "--json"], typed_key=True
            )
            if not outcome.ok:
                raise Failure.from_outcome(outcome)
            data = result.data
            site = data.get("site") if isinstance(data, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            if not isinstance(site, str):
                raise Failure.own(
                    12,
                    "lower_failed",
                    "ticketctl sites resolve named no site",
                    tool="ticketctl",
                    details={"cause": "bad_output"},
                )
        self._board_for_site(site)
        self._check_board_flag(site)
        return site, key, f"{site}:{key}"

    def _check_board_flag(self, site: str) -> None:
        """``--board B``: the chosen ticket's site must equal B's site."""
        if self.req.board is not None and self.data["boards"][self.req.board]["site"] != site:
            raise Failure.own(
                20,
                "refused",
                "the ticket is not on the site of --board",
                reason="unmapped",
                details={"why": "no_board"},
            )

    # --- step 1: the gate -----------------------------------------------------------------------

    def capacity(self) -> int | None:
        """``effective_free`` of the jobs queue (``None``: unbounded)."""
        queue = self.data["jobs"]["queue"]
        data = self._read(
            "jobsctl", ["capacity", "--queue", queue, "--json"], subject=Subject.OTHER
        )
        for entry in data.get("queues") or []:
            if isinstance(entry, dict) and entry.get("queue") == queue:  # pyright: ignore[reportUnknownMemberType]
                free = entry.get("effective_free")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
                if isinstance(free, int) and not isinstance(free, bool):
                    return free
        return None

    def gate(self) -> StartOutput | None:
        """Step 1 (``--auto`` only): ``None`` to go on, else the exit 22 result."""
        capacity = self.capacity()
        conn = self._read_conn()  # a dry run without a state.db has no pending starts
        pending = workstore.count_open_pending(conn, "start") if conn is not None else 0
        reason: str | None = None
        if capacity is not None and capacity - pending <= 0:
            reason = "no_capacity"
        elif pending >= int(self.data["start"]["max_pending"]):
            reason = "pending_exists"
        if reason is None:
            return None
        return self._nothing(reason)

    @staticmethod
    def _nothing(reason: str) -> StartOutput:
        return StartOutput(
            22,
            {"nothing_to_start": True, "reason": reason},
            [f"nothing to start ({reason})"],
        )

    # --- step 2: lookup, lease and claim --------------------------------------------------------

    def _take_lease(self, work_id: str) -> Lease:
        assert self.svc.leases is not None
        lease = self.svc.leases.acquire("ticket", work_id, timeout=LEASE_WAIT_SECONDS)
        self.lease = lease
        return lease

    def _load(self, work_id: str) -> sqlite3.Row | None:
        assert self.svc.store is not None
        return workstore.load_item(self.svc.store.conn, work_id)

    def _phase_refusal(self, item: sqlite3.Row, key: str) -> Failure:
        phase = str(item["phase"])
        if phase in PHASE_HINTS:
            hint = PHASE_HINTS[phase]
        elif phase == "merged":
            outstanding = item["cleanup_claim"] == "held" or item["cleanup_teardown"] in (
                "pending",
                "refused",
            )
            hint = "stop" if outstanding else f"prune --item {key}"
        else:  # stopped, failed (a restart under --auto) or a phase of a newer store
            hint = "start" if phase == "failed" else "stop"
        return Failure.own(
            20,
            "refused",
            f"the ticket already has a work item in phase {phase}",
            reason="already_started",
            details={"phase": phase, "hint": hint},
        )

    def _restart_check(self, item: sqlite3.Row | None, key: str) -> bool:
        """Refuse by phase; ``True`` for a restart of a ``stopped`` or ``failed`` item. Under
        ``--auto`` a ``stopped`` item is refused."""
        if item is None:
            return False
        phase = str(item["phase"])
        if phase == "failed" or (phase == "stopped" and not self.req.auto):
            return True
        raise self._phase_refusal(item, key)

    def _claim_candidate(self) -> Candidate | StartOutput:
        if self.req.key is not None:
            return self._claim_keyed()
        return self._claim_next()

    def _claim_keyed(self) -> Candidate:
        assert self.svc.claims is not None
        site, key, work_id = self._resolve_key()
        self._take_lease(work_id)
        item = self._load(work_id)
        restart = self._restart_check(item, key)
        try:
            result = self.svc.claims.claim(site, key, work_id=work_id)
        except ClaimError as exc:
            raise Failure.own(2, "invalid_argument", str(exc), reason="invalid_argument") from exc
        if not result.held or result.claim is None:
            raise self._claim_failure(result)
        return Candidate(site, key, work_id, result.claim, result.renewed, item, restart)

    def _claim_next(self) -> Candidate | StartOutput:
        assert self.svc.claims is not None and self.svc.store is not None
        board = self.req.board
        queue_board = self.data["boards"][board].get("queue_board") if board else None
        try:
            result = self.svc.claims.next_claim(
                board=queue_board,
                refused_keys=self.req.refused_keys,
                owned=held_work_ids(self.svc.store.conn),
            )
        except ClaimError as exc:
            raise Failure.own(2, "invalid_argument", str(exc), reason="invalid_argument") from exc
        if result.status == "empty":
            return self._nothing("empty")
        if not result.held or result.claim is None:
            raise self._claim_failure(result)
        claim = result.claim
        site, key = claim.get("site"), claim.get("key")
        if (
            not isinstance(site, str)
            or SITE_RE.fullmatch(site) is None
            or not isinstance(key, str)
            or not keys.is_key(key)
            or claim.get("holder") != self.svc.claims.holder
        ):
            # not a claim this store can address or owns: nothing is released (a release would
            # name a key or site ticket-queue never confirmed as ours)
            raise Failure.own(
                12,
                "lower_failed",
                "ticket-queue claimed a ticket with no usable key",
                tool="ticket-queue",
                details={"cause": "bad_output"},
            )
        cand = Candidate(site, key, f"{site}:{key}", claim, result.renewed, None, False)
        self.candidate = cand
        if key in self.req.refused_keys:
            # ticket-queue ignored the ``key NOT IN`` query: never work the ticket twice in one
            # run. The claim is given up plainly unless an item holds it, and the run ends.
            self._end_on_repeat(cand)
        try:
            self._check_board_flag(site)
            conn = self.svc.store.conn
            found = find_work_ids(conn, f"{site}:{key}")
            if len(found) > 1:
                raise Failure.own(
                    21,
                    "ambiguous_key",
                    "the claimed key matches several work items",
                    details={"candidates": found},
                )
            if found:
                cand.work_id = found[0]
            self._take_lease_after_claim(cand)
            item = self._load(cand.work_id)
            cand.item = item
            if item is not None:
                cand.restart = self._restart_check(item, key)
        except Failure as exc:
            self._release_found(cand, exc)
            raise
        except StateError as exc:
            # A busy ticket lease: the claim is left alone. The holder of the lease may be
            # working this very claim (a claim recovered after a lost answer, or the same key
            # claimed again by a concurrent start of this holder); an orphan is swept by
            # ``sync``. Any other state error: ``run`` releases an ``--auto`` claim; a human
            # start gives up its own claim plainly here (never a recovered one, which may be
            # another start's).
            if exc.reason != "busy" and not self.req.auto and not result.recovered:
                self._release(cand, Outcome.HUMAN_BEFORE_APPLY)
            raise
        return cand

    def _end_on_repeat(self, cand: Candidate) -> NoReturn:
        conn = self._read_conn()
        held = held_work_ids(conn) if conn is not None else set()
        if cand.work_id.upper() not in {h.upper() for h in held}:
            self._release(cand, Outcome.TRANSIENT_BEFORE_APPLY)
        failure = Failure.own(
            12,
            "lower_failed",
            "ticket-queue returned a ticket this run already refused",
            tool="ticket-queue",
            details={"cause": "refused_key_returned"},
            transient=True,
        )
        failure.decision = decide(Outcome.TRANSIENT_BEFORE_APPLY, auto=self.req.auto)
        raise failure

    def _take_lease_after_claim(self, cand: Candidate) -> None:
        self._take_lease(cand.work_id)

    @staticmethod
    def _claim_failure(result: ClaimResult) -> Failure:
        outcome = result.call.outcome
        if result.call.failure is not None:
            return Failure.from_lower(result.call.failure)
        if outcome is not None and not outcome.ok and outcome.error is not None:
            return Failure.from_outcome(outcome)
        return Failure.own(
            12,
            "lower_failed",
            "the claim could not be confirmed with ticket-queue",
            tool="ticket-queue",
            details={"cause": "claim_unresolved"},
            transient=True,
        )

    # --- release --------------------------------------------------------------------------------

    def _release(
        self,
        cand: Candidate,
        outcome: Outcome,
        *,
        transient: bool = False,
        retryable: bool = False,
    ) -> Decision:
        """Release the claim as the Claim release rules say, and record it on an existing item."""
        decision = decide(outcome, auto=self.req.auto, transient=transient, retryable=retryable)
        if decision.mode is ReleaseMode.NONE or self.svc.claims is None:
            return decision
        released = self.svc.claims.release(cand.site, cand.key, decision.mode, work_id=cand.work_id)
        if released.gone and cand.item is not None and self.svc.store is not None and self.lease:
            with self.svc.store.transaction(self.lease) as conn:
                mark_released(conn, cand.work_id)
        return decision

    def _release_found(self, cand: Candidate, failure: Failure) -> None:
        """The claim of a keyless start whose item was refused (found after the claim)."""
        item_phase = None
        item = cand.item
        if item is None:
            conn = self._read_conn()
            row = workstore.load_item(conn, cand.work_id) if conn is not None else None
            item_phase = str(row["phase"]) if row is not None else None
        else:
            item_phase = str(item["phase"])
        if failure.reason == "already_started" and item_phase in ACTIVE_ITEM_PHASES:
            # the claim belongs to the item when the answer says it was renewed, or when the item
            # itself says it holds one (``next --claim`` prints no ``renewed`` flag)
            holds = cand.renewed is True or (item is not None and item["cleanup_claim"] == "held")
            outcome = Outcome.FOUND_ACTIVE_ITEM if holds else Outcome.AUTO_ALREADY_STARTED
        elif failure.reason == "already_started":
            outcome = Outcome.FOUND_FINISHED_ITEM
        else:
            outcome = self._failure_outcome(failure)
        failure.decision = self._release(
            cand, outcome, transient=failure.transient, retryable=failure.retryable
        )

    def _failure_outcome(self, failure: Failure) -> Outcome:
        """The release row of a refusal or failure before step 10."""
        if not self.req.auto:
            return Outcome.HUMAN_BEFORE_APPLY
        if failure.reason == "already_started":
            return Outcome.AUTO_ALREADY_STARTED
        if failure.permanent:
            return Outcome.AUTO_PERMANENT
        return Outcome.TRANSIENT_BEFORE_APPLY

    def _evaluate_releasing(self, cand: Candidate) -> Prepared:
        try:
            return self.evaluate(cand)
        except Failure as exc:
            exc.decision = self._release(
                cand,
                self._failure_outcome(exc),
                transient=exc.transient,
                retryable=exc.retryable,
            )
            raise

    # --- steps 3 to 6: read, resolve, preconditions, plan ---------------------------------------

    def _me_id(self, site: str) -> str | None:
        if site not in self._me:
            data = self._read("ticketctl", ["whoami", "--site", site, "--json"])
            value = data.get("account_id")
            self._me[site] = value if isinstance(value, str) and value else None
        return self._me[site]

    def _modes(self, repo_id: str | None) -> tuple[str, bool]:
        mode = self.cfg.effective("agent.mode", repo_id=repo_id, flag=self.req.mode)
        if self.origin is not None:
            return mode, self.origin.unattended
        # ``start --auto`` is always unattended, whoever the actor is (Unattended runs)
        return mode, self.req.auto or preconditions.is_unattended(mode, self.svc.actor)

    def _check_reporter(
        self, ticket: Mapping[str, Any], board: Mapping[str, Any], me: str | None
    ) -> None:
        reporter = ticket.get("reporter")
        reporter_id = account_id(reporter)
        if not preconditions.reporter_trusted(reporter_id, me, board.get("trusted_authors") or []):
            raise Failure.own(
                20,
                "refused",
                "the reporter of the ticket is not trusted for an unattended start",
                reason="untrusted_reporter",
                details={"reporter": _shown(reporter_id)},
            )

    def read_ticket(self, site: str, key: str) -> dict[str, Any]:
        """Step 3: ``ticketctl get`` of the one ticket."""
        data = self._read(
            "ticketctl", ["get", key, "--site", site, "--fields", TICKET_FIELDS, "--json"]
        )
        ticket = first_ticket(data)
        if ticket is None:
            raise Failure.own(
                10, "not_found", "ticketctl returned no ticket for the key", tool="ticketctl"
            )
        return ticket

    def evaluate(
        self,
        cand: Candidate,
        *,
        replan: bool = False,
        only: str | None = None,
        queue_full: bool = False,
    ) -> Prepared:
        """Steps 3 to 6 against live data. Raises ``Failure``; nothing is changed. With
        ``replan`` (a ``stale_ticket`` answer) the checks that cannot change since the first
        pass (``wtctl locate``, the bundle, the job pre-check) are not repeated and
        ``queue_full`` (computed by the first pass) is carried over. With ``only`` (the name of a
        later write whose predecessor landed) the reporter and precondition checks are skipped,
        because the ticket now shows what the earlier writes did, and only that write is
        planned."""
        site = cand.site
        ticket = self.read_ticket(site, cand.key)
        canonical = canonical_key(ticket)
        if canonical is None:
            raise Failure.own(
                12,
                "lower_failed",
                "ticketctl returned a ticket without a usable key",
                tool="ticketctl",
                details={"cause": "bad_output"},
            )
        board_name, board = self._board_for_site(site)
        me = self._me_id(site)
        # step 4: repository, branch, base (configuration only: no call is made before the
        # reporter rule, which needs the repository's own ``agent.mode``)
        rules = boards.rules_from_config(board_name, board["repos"])
        facts = boards.TicketFacts(
            key=canonical,
            labels=labels_of(ticket),
            epic=epic_key(ticket),
            issue_type=issue_type(ticket),
        )
        rule = boards.resolve_repo(rules, facts)
        if rule is None:
            raise Failure.own(
                20,
                "refused",
                "no repository rule matches the ticket",
                reason="unmapped",
                details={"why": "no_rule"},
            )
        repo, base = rule.repo, rule.base
        mode, unattended = self._modes(repo)
        if unattended and only is None:
            self._check_reporter(ticket, board, me)
        raw_title = ticket.get("title")
        title: str = raw_title if isinstance(raw_title, str) else ""
        branch = boards.branch_name(
            canonical,
            title,
            issue_type(ticket),
            (board.get("branch") or {}).get("types"),
        )
        if not replan:
            self._locate(repo)
            self._check_bundle()
        # step 5: preconditions and the job pre-check
        started = self._started_rule(board_name, board)
        live = status_name(ticket)
        if only is None:
            self._preconditions(board_name, board, ticket, me, started, live, cand.restart)
        skill = self.cfg.effective("agent.skill", repo_id=repo, flag=self.req.skill)
        sandbox = self.cfg.effective("agent.sandbox", repo_id=repo, flag=self.req.sandbox)
        setting_sources = self.cfg.setting_sources(unattended=unattended, repo_id=repo)
        if self.data["jobs"]["enabled"] and not replan:
            self._job_precheck(cand, canonical)
            free = self.capacity()
            queue_full = free is not None and free <= 0
        # step 6: the plan
        assert live is not None
        writes = self._plan(site, canonical, board_name, board, started, live, only=only)
        plans: dict[str, Plan | None] = {"transition": None, "sprint": None}
        for write in writes:
            plans[write.name] = write.plan
        return self._prepared(
            cand,
            ticket=ticket,
            canonical=canonical,
            board_name=board_name,
            board=board,
            title=title,
            repo=repo,
            base=base,
            branch=branch,
            mode=mode,
            skill=skill,
            sandbox=sandbox,
            unattended=unattended,
            setting_sources=setting_sources,
            started=started,
            live=live,
            writes=writes,
            plans=plans,
            me=me,
            queue_full=queue_full,
        )

    def _locate(self, repo: str) -> None:
        """Step 4: ``wtctl locate`` (read: it changes no ticket or pull request, so it carries no
        audit attempt; wtctl may clone when its own ``auto_clone`` is on)."""
        if repo.startswith("-"):
            # wtctl documents no ``--`` separator, so a flag-like repository id is never sent
            raise self._unresolved(repo, None)
        result, outcome = self._call(
            "wtctl", ["locate", repo, "--json"], subject=Subject.OTHER, unaudited_locate=True
        )
        if result.exit_code == 0:
            data = result.data
            if isinstance(data, dict) and isinstance(data.get("clone_path"), str):  # pyright: ignore[reportUnknownMemberType]
                return
            raise self._unresolved(repo, None)
        if result.exit_code in (10, 12, 20, 21):
            raise self._unresolved(repo, result)
        if outcome.error is not None:
            raise Failure.from_outcome(outcome)
        raise self._unresolved(repo, result)

    def _unresolved(self, repo: str, result: LowerResult | None) -> Failure:
        details: dict[str, Any] = {"repo": sanitize_text(repo, limit=256)}
        lower: Any = None
        code: str | None = None
        if result is not None:
            failure = result.failure()
            lower, code = failure.lower_error, failure.lower_code
            details["lower_error"] = lower
        body: dict[str, Any] = {
            "code": "repo_unresolved",
            "message": "wtctl cannot resolve the repository of the ticket",
            "reason": None,
            "details": details,
            "tool": "wtctl",
            "lower_code": code,
            "lower_error": lower,
            "hook": None,
            "hook_stderr": None,
            "decision_ids": [],
        }
        return Failure(12, body)

    def _check_bundle(self) -> None:
        try:
            bundle.read_marker()
            bundle.profile_path()
        except bundle.BundleError as exc:
            raise Failure.own(
                12,
                "lower_failed",
                "the bundled plugin is unusable",
                reason="plugin_unusable",
                details={"cause": exc.reason},
            ) from exc

    def _started_rule(self, board_name: str, board: Mapping[str, Any]) -> statusmap.Rule:
        smap = statusmap.status_map_from_config(
            board_name, board.get("status_map") or {}, self.data["defaults"]["confirm"]
        )
        rule = smap.rules.get("started")
        if rule is None:
            raise Failure.own(
                2,
                "invalid_argument",
                f"boards.{board_name}.status_map.started is not configured",
                reason="invalid_config",
                details={"key": f"boards.{board_name}.status_map.started"},
            )
        return rule

    def _preconditions(
        self,
        board_name: str,
        board: Mapping[str, Any],
        ticket: Mapping[str, Any],
        me: str | None,
        started: statusmap.Rule,
        live: str | None,
        restart: bool,
    ) -> None:
        checks = preconditions.preconditions_from_config(
            board_name, board.get("preconditions") or []
        )
        verdict = preconditions.evaluate(checks, preconditions.facts_from_ticket(ticket, me))
        refusals = verdict.refusals
        if restart and live is not None and live.casefold() == started.to.casefold():
            # a restart passes status_in when the status already equals started.to
            refusals = tuple(r for r in refusals if r.check != "status_in")
        if refusals:
            raise self._precondition_failure(preconditions.Verdict(refusals), live)
        if prompt_bytes(ticket) > prompt.MAX_PROMPT_BYTES:
            raise self._precondition_failure_rules(["prompt_too_large"], live)
        allowed = started.from_
        ok = live is not None and (
            allowed is None
            or live.casefold() in {s.casefold() for s in allowed}
            or (restart and live.casefold() == started.to.casefold())
        )
        if not ok:
            raise self._precondition_failure_rules(["started.from"], live)

    @staticmethod
    def _precondition_failure(verdict: preconditions.Verdict, live: str | None) -> Failure:
        return Failure.own(
            20,
            "refused",
            "the ticket fails the preconditions of its board",
            reason="precondition_failed",
            details=verdict.details(live),
        )

    @staticmethod
    def _precondition_failure_rules(rules: list[str], live: str | None) -> Failure:
        return Failure.own(
            20,
            "refused",
            "the ticket fails the preconditions of its board",
            reason="precondition_failed",
            details={"rules": rules, "current_status": live, "unknown": []},
        )

    def _job_spec(self, cand: Candidate) -> JobSpec:
        try:
            return build_spec(
                work_id=cand.work_id,
                key=cand.work_id[len(cand.site) + 1 :],
                queue=self.data["jobs"]["queue"],
                state_dir=self.svc.state_dir,
                kill_grace=self.data["jobs"]["kill_grace"],
                pass_env=self.data["jobs"]["pass_env"],
                executable=self.svc.executable,
                config_path=self.req.config_path,
                actor=self.svc.actor,
                decision_ids=self.decision_ids,
            )
        except JobSpecError as exc:
            raise Failure.own(2, "invalid_argument", str(exc), reason="invalid_config") from exc

    def _job_precheck(self, cand: Candidate, key: str) -> None:
        """Step 5: ``jobsctl add --dry-run`` with the flags of step 11."""
        spec = self._job_spec(cand)
        result, outcome = self._call("jobsctl", spec.add_args(dry_run=True), subject=Subject.OTHER)
        if not outcome.ok:
            raise Failure.from_outcome(outcome)
        data = result.data if isinstance(result.data, dict) else {}
        for warning in data.get("warnings") or []:  # pyright: ignore[reportUnknownVariableType, reportUnknownMemberType]
            if isinstance(warning, dict) and warning.get("code") == "pass_env_undefined":  # pyright: ignore[reportUnknownMemberType]
                raise Failure.own(
                    12,
                    "lower_failed",
                    "a --pass-env variable is not defined in jobsctl's environment",
                    tool="jobsctl",
                    details={"cause": "pass_env_undefined"},
                )
        job = data.get("job")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if not isinstance(job, dict):
            return
        job_id = job.get("id")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if not (ours(job) and job_matches(job, spec)):  # pyright: ignore[reportUnknownArgumentType]
            raise Failure.own(
                20,
                "refused",
                "another job holds the unique key of this ticket",
                reason="job_key_taken",
                details={"job_id": _shown(job_id)},
            )
        raise Failure.own(
            20,
            "refused",
            "a job of this work item already exists",
            reason="already_started",
            details={"phase": "starting", "hint": "sync", "job_id": _shown(job_id)},
        )

    def _transition_args(
        self, key: str, site: str, started: statusmap.Rule, live: str
    ) -> list[str]:
        args = ["transition", key, "--site", site, f"--to={started.to}"]
        if started.assign == "me":
            args += ["--assign", "me"]
        if started.resolution is not None:
            args.append(f"--resolution={started.resolution}")
        args.append(f"--if-status={live}")
        return args

    def _sprint_args(
        self, key: str, site: str, board: Mapping[str, Any], started: statusmap.Rule
    ) -> list[str]:
        args = ["sprint", "add", key, "--site", site]
        if board.get("sprint_board"):
            args += ["--board", str(board["sprint_board"])]
        args.append(f"--sprint={started.sprint}")
        return args

    def _decision_args(self) -> list[str]:
        return [f"--decision-id={d}" for d in self.decision_ids]

    @staticmethod
    def _sprint_board_failure(
        outcome: LowerOutcome, board_name: str, board: Mapping[str, Any]
    ) -> Failure | None:
        """The refusal of a sprint-board failure of ``sprint add`` (docs/interface.md, Boards):
        ticketctl derives the board when ``sprint_board`` is not set, and a board it cannot pick
        is a configuration problem, never a missing ticket (exit 12, permanent). ``None`` for any
        other failure."""
        error = outcome.error
        if error is None:
            return None
        lower = error.get("lower_error")
        lower = lower if isinstance(lower, dict) else {}
        lower_code = lower.get("code")
        details = lower.get("details")
        option = details.get("option") if isinstance(details, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        key = f"boards.{board_name}.sprint_board"
        configured = bool(board.get("sprint_board"))
        if lower_code == "ambiguous_board":
            message = (
                f"{key} matches several boards: set it to the board id"
                if configured
                else f"ticketctl finds several boards for the site: set {key} to the board id"
            )
        elif lower_code == "not_found" and option == "board":
            message = (
                f"{key} matches no board: fix it"
                if configured
                else f"ticketctl finds no board for the ticket's project: set {key} to the board id"
            )
        elif lower_code == "lookup_incomplete":
            message = (
                "ticketctl's board or sprint lookup was cut off, so it picks nothing "
                f"(it is not retried): set {key} to the board id or use a numeric started.sprint"
            )
        elif lower.get("reason") == "invalid_value" and option == "board":
            message = (
                f"the board has no sprints (a kanban board): set {key} to the id of a scrum board"
            )
        else:
            return None
        body = {**error, "message": message}
        if outcome.exit_code == 10:  # not the ticket: the board
            body["code"] = "lower_failed"
        return Failure(12, body, transient=False, retryable=False)

    def _plan(
        self,
        site: str,
        key: str,
        board_name: str,
        board: Mapping[str, Any],
        started: statusmap.Rule,
        live: str,
        *,
        only: str | None = None,
    ) -> list[Write]:
        """Step 6: the dry-run plans; only the non-empty ones are writes (with ``only``, just
        the write of that name is planned)."""
        writes: list[Write] = []
        pending_writes = [
            ("transition", "transition", self._transition_args(key, site, started, live)),
        ]
        if started.sprint is not None:
            pending_writes.append(
                ("sprint", "sprint_add", self._sprint_args(key, site, board, started))
            )
        for name, action, args in pending_writes:
            if only is not None and name != only:
                continue
            full = [*args, "--actor", self.svc.actor, "--dry-run", "--json"]
            result, outcome = self._call("ticketctl", full, subject=Subject.NAMED)
            if not outcome.ok:
                if name == "sprint":
                    refusal = self._sprint_board_failure(outcome, board_name, board)
                    if refusal is not None:
                        raise refusal
                raise Failure.from_outcome(outcome)
            try:
                plan = parse_plan(result.data, live_status=live)
            except PlanError as exc:
                raise Failure.own(
                    12,
                    "lower_failed",
                    "ticketctl printed a plan ticket-work cannot read",
                    tool="ticketctl",
                    details={"cause": "bad_output"},
                ) from exc
            if not plan.empty:
                writes.append(Write(name, action, args, plan))
        return writes

    def _prepared(
        self,
        cand: Candidate,
        *,
        ticket: dict[str, Any],
        canonical: str,
        board_name: str,
        board: Mapping[str, Any],
        title: str,
        repo: str,
        base: str,
        branch: str,
        mode: str,
        skill: str,
        sandbox: str,
        unattended: bool,
        setting_sources: list[str],
        started: statusmap.Rule,
        live: str,
        writes: list[Write],
        plans: dict[str, Plan | None],
        me: str | None,
        queue_full: bool,
    ) -> Prepared:
        previous = previous_of(ticket)
        assignee = account_id(ticket.get("assignee"))
        transition = plans["transition"]
        sprint = plans["sprint"]
        intent = {
            "assign": bool(
                transition is not None and "assign" in transition.kinds and assignee is None
            ),
            "sprint_id": sprint.sprint_id if sprint is not None else None,
        }
        started_status = (
            transition.target_status
            if transition is not None and "transition" in transition.kinds
            else None
        )
        requested = {k for k in cand.requested_keys}
        existing = cand.item
        if existing is not None:
            requested.update(json.loads(existing["requested_keys"] or "[]"))
            requested.add(str(existing["key"]))
        requested.add(cand.work_id[len(cand.site) + 1 :])
        requested.add(cand.key)
        requested.discard(canonical)
        reporter = ticket.get("reporter") if isinstance(ticket.get("reporter"), dict) else None
        reporter_id = account_id(reporter)
        display_name = reporter.get("display_name") if reporter else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        trusted = preconditions.reporter_trusted(
            reporter_id, me, board.get("trusted_authors") or []
        )
        settings = {
            "mode": mode,
            "skill": skill,
            "sandbox": sandbox,
            "permission_profile": self.cfg.effective("agent.permission_profile", repo_id=repo),
            "setting_sources": setting_sources,
            "env_allowlist": self.cfg.effective("agent.env_allowlist", repo_id=repo),
            "plugin_dirs": self.cfg.effective("agent.plugin_dirs", repo_id=repo),
            "model": self.cfg.effective("agent.model", repo_id=repo),
            "timeout": self.cfg.effective("agent.timeout", repo_id=repo),
            "unattended": unattended,
            "actor": self.origin.actor if self.origin is not None else self.svc.actor,
            "decision_ids": list(self.decision_ids),
        }
        hashes = {w.name: w.plan.sha256 for w in writes}
        return Prepared(
            cand=cand,
            key=canonical,
            requested_keys=sorted(requested),
            board_name=board_name,
            board=board,
            title=title,
            repo=repo,
            base=base,
            branch=branch,
            mode=mode,
            skill=skill,
            sandbox=sandbox,
            unattended=unattended,
            setting_sources=setting_sources,
            settings=settings,
            rule=started,
            live_status=live,
            previous=previous,
            intent=intent,
            started_status=started_status,
            start_assignee=assignee,
            ticket=ticket,
            plans=plans,
            writes=writes,
            plan_hashes=hashes,
            launch_sha256=launch_hash(
                repo=repo,
                base=base,
                branch=branch,
                mode=mode,
                sandbox=sandbox,
                setting_sources=setting_sources,
                skill=skill,
                reporter_account_id=reporter_id,
                unattended=unattended,
            ),
            reporter_account_id=reporter_id,
            reporter_display_name=display_name if isinstance(display_name, str) else None,
            reporter_trusted=trusted,
            queue_full=queue_full,
            warnings=[{"code": "queue_full", "message": "the job will wait in the queue"}]
            if queue_full
            else [],
        )

    # --- dry run --------------------------------------------------------------------------------

    def _dry_run(self) -> StartOutput:
        """Steps 0 to 6 by reading and dry-running only: no hook, no dialog, no lease, nothing
        stored or claimed."""
        req = self.req
        store_id = self.svc.store.store_id if self.svc.store is not None else DRY_RUN_STORE_ID
        holder = f"ticket-work:{self.data['instance']}:{store_id}"
        site = key = work_id = ""
        if req.key is not None:
            site, key, work_id = self._resolve_key()
            args = ["claim", key, "--site", site, "--holder", holder]
        else:
            args = ["next", "--claim", "--holder", holder]
            if req.board is not None:
                queue_board = self.data["boards"][req.board].get("queue_board")
                args += ["--board", queue_board]
            query = refused_query(req.refused_keys)
            if query is not None:
                args += ["--query", query]
        if self.data["claim"]["ttl"] is not None:
            args += ["--ttl", str(self.data["claim"]["ttl"])]
        result, outcome = self._call(
            "ticket-queue", [*args, "--dry-run", "--json"], subject=Subject.NAMED
        )
        if outcome.kind == "nothing_to_start":
            return self._nothing("empty")
        if not outcome.ok:
            raise Failure.from_outcome(outcome)
        data = result.data if isinstance(result.data, dict) else {}
        claim: dict[str, Any] | None = data.get("claim")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if req.key is None:
            if not isinstance(claim, dict) or not isinstance(claim.get("key"), str):
                raise Failure.own(
                    12, "lower_failed", "ticket-queue named no ticket", tool="ticket-queue"
                )
            site, key = str(claim["site"]), str(claim["key"])
            work_id = f"{site}:{key}"
            if keys.is_key(key):  # the scan loop names this key if the ticket is refused
                self.candidate = Candidate(site, key, work_id, claim, None, None, False)
        try:
            if req.key is None:
                self._check_board_flag(site)
            conn = self._read_conn()
            item = workstore.load_item(conn, work_id) if conn is not None else None
            restart = self._restart_check(item, key)
            cand = Candidate(site, key, work_id, claim, data.get("renewed"), item, restart)
            prep = self.evaluate(cand)
        except Failure as exc:
            if req.auto:  # nothing was claimed: the decision the run would have made
                exc.decision = decide(
                    self._failure_outcome(exc),
                    auto=True,
                    transient=exc.transient,
                    retryable=exc.retryable,
                )
            raise
        return self._output(
            prep,
            work=None,
            claim=claim,
            applied=[],
            pending=None,
            job=None,
            dry_run=True,
        )

    # --- steps 7 and 8: hooks and the confirmation ----------------------------------------------

    def _ref(self, prep: Prepared, phase: str | None) -> WorkRef:
        return WorkRef(
            work_id=prep.cand.work_id,
            repo=prep.repo,
            board=prep.board_name,
            site=prep.cand.site,
            key=prep.key,
            phase=phase,
            actor=self.svc.actor,
            decision_ids=self.decision_ids,
        )

    def _add_decisions(self, result: PreResult) -> None:
        for decision_id in result.decision_ids:
            if decision_id not in self.decision_ids and len(self.decision_ids) < 16:
                self.decision_ids.append(decision_id)

    def run_hooks(self, prep: Prepared) -> tuple[PreResult | None, bool]:
        """Step 7: ``pre-enqueue`` on the work item, then ``pre-transition`` for each planned
        write. Returns the vetoing or escalating result (a veto wins) and the gate signal."""
        item = prep.cand.item
        phase = str(item["phase"]) if item is not None else None
        results: list[PreResult] = []
        if "pre-enqueue" not in self.skip_hooks:
            enqueue = self.svc.hooks.run_pre(
                "pre-enqueue", build_payload("pre-enqueue", self._ref(prep, phase))
            )
            self._add_decisions(enqueue)
            results.append(enqueue)
        gates: list[bool] = []
        if not results or results[0].verdict != "veto":
            for write in prep.writes:
                if "pre-transition" in self.skip_hooks:
                    break
                result = self._pre_transition(prep, write, phase)
                results.append(result)
                gates.append(result.gate_allows)
                if result.verdict == "veto":
                    break
        for result in results:
            if result.verdict == "veto":
                return result, False
        for result in results:
            if result.verdict == "escalate":
                return result, False
        return None, bool(gates) and all(gates)

    def _pre_transition(self, prep: Prepared, write: Write, phase: str | None) -> PreResult:
        payload = build_payload(
            "pre-transition",
            self._ref(prep, phase or "applying"),
            event="started",
            rule="started",
            plan=write.plan.summary(),
        )
        result = self.svc.hooks.run_pre("pre-transition", payload)
        self._add_decisions(result)
        return result

    def gate_stop(
        self, writes: Sequence[Write], request: ConfirmRequest
    ) -> beforeconfirm.GateStop | None:
        """ticketctl's ``before_confirm`` gate (Before-confirm gate): asked only when the matrix
        would end in a question or a pending record (rows 5, 7, 8) and a write is planned."""
        if not writes or not beforeconfirm.is_gated(request):
            return None
        return beforeconfirm.check(
            self.svc.gateway, writes, actor=self.svc.actor, decision_ids=self.decision_ids
        )

    @staticmethod
    def gate_failure(stop: beforeconfirm.GateStop) -> Failure:
        return Failure(
            stop.exit_code, stop.body, transient=stop.transient, retryable=stop.retryable
        )

    def _veto(self, result: PreResult) -> Failure:
        outcome = result.vetoed_by
        assert outcome is not None
        return Failure.own(
            11,
            "hook_vetoed",
            f"the {outcome.hook} hook vetoed the start",
            details={"hook": outcome.hook},
            hook=outcome.hook,
            hook_stderr=sanitize_text(outcome.stderr, limit=4096),
            decision_ids=self.decision_ids,
        )

    def _confirm_request(self, prep: Prepared, gate: bool) -> ConfirmRequest:
        return ConfirmRequest(
            work_id=prep.cand.work_id,
            key=prep.key,
            title=prep.title,
            actor=self.svc.actor,
            human=self.svc.human,
            tty=self.svc.tty and not self.req.auto,  # ``--auto`` never prompts
            yes=self.req.yes,
            rule_confirm=self.cfg.rule_confirm({"confirm": prep.rule.confirm}),
            gate_allows=gate,
            empty_plan=prep.empty,
            queue_full=prep.queue_full,
            repo=prep.repo,
            branch=prep.branch,
            base=prep.base,
            mode=prep.mode,
            sandbox=prep.sandbox,
            setting_sources=prep.setting_sources,
            reporter_account_id=prep.reporter_account_id,
            reporter_display_name=prep.reporter_display_name,
            reporter_trusted=prep.reporter_trusted,
            changes=prep.changes,
        )

    def _decide_and_apply(self, prep: Prepared, cand: Candidate) -> StartOutput:
        """Steps 7 and 8, then (for a go) steps 9 to 12."""
        try:
            blocking, gate = self.run_hooks(prep)
            if blocking is not None and blocking.verdict == "veto":
                raise self._veto(blocking)
            if blocking is not None:  # an escalation records a pending start
                escalated = blocking.escalated_by
                assert escalated is not None
                return self._record_pending(prep, escalated_by=escalated.hook)
            request = self._confirm_request(prep, gate)
            stop = self.gate_stop(prep.writes, request)
            if stop is not None:
                if stop.kind == "escalate":  # ticketctl's own hook: a pending start, no question
                    return self._record_pending(prep, escalated_by="ticketctl")
                raise self.gate_failure(stop)
            verdict = self.svc.confirmation.decide(request)
        except Failure as exc:
            exc.decision = self._release(
                cand,
                self._failure_outcome(exc),
                transient=exc.transient,
                retryable=exc.retryable,
            )
            raise
        if verdict is Verdict.DECLINED:
            failure = Failure.own(20, "refused", "the start was declined", reason="declined")
            failure.decision = self._release(cand, Outcome.HUMAN_BEFORE_APPLY)
            raise failure
        if verdict is Verdict.PENDING:
            return self._record_pending(prep, escalated_by=None)
        if matrix_row(request) == 7:  # the dialog said yes and held the lease for a while
            self._renew_after_dialog(cand)
        return self.apply(prep, cand)

    def _renew_after_dialog(self, cand: Candidate, *, release: bool = True) -> None:
        """After a dialog "yes", before anything is applied: renew the claim and check it is
        still ours (a refused renewal tries a new ``claim``, as ``confirm`` does). A claim that
        cannot be had again is ``claim_lost`` and is not released (it is not ours); any other
        failure releases as before the apply, unless ``release`` is off (the caller releases)."""
        assert self.svc.claims is not None
        claims = self.svc.claims
        try:
            try:
                result = claims.claim(cand.site, cand.key, renew=True, work_id=cand.work_id)
                if not result.held and result.status == "refused":
                    result = claims.claim(cand.site, cand.key, work_id=cand.work_id)
                    if result.status == "refused":
                        raise Failure.own(
                            20,
                            "refused",
                            "the claim on the ticket cannot be taken again",
                            reason="claim_lost",
                            details={"lower_reason": result.reason or "refused"},
                        )
            except ClaimError as exc:
                raise Failure.own(
                    2, "invalid_argument", str(exc), reason="invalid_argument"
                ) from exc
            if not result.held or result.claim is None:
                raise self._claim_failure(result)
        except Failure as exc:
            if release and exc.reason != "claim_lost":
                exc.decision = self._release(
                    cand,
                    self._failure_outcome(exc),
                    transient=exc.transient,
                    retryable=exc.retryable,
                )
            raise
        cand.claim = result.claim

    # --- the pending start ----------------------------------------------------------------------

    def _overrides(self) -> dict[str, str]:
        return {
            name: value
            for name, value in (
                ("skill", self.req.skill),
                ("mode", self.req.mode),
                ("sandbox", self.req.sandbox),
            )
            if value is not None
        }

    def _item_fields(self, prep: Prepared) -> dict[str, Any]:
        return {
            "board": prep.board_name,
            "title": prep.title[:1024],
            "repo": prep.repo,
            "branch": prep.branch,
            "base": prep.base,
            "requested_keys": prep.requested_keys,
            "previous": prep.previous,
            "intent": prep.intent,
            "start_assignee": prep.start_assignee,
            "plan_sha256": prep.plan_hashes,
            "launch_sha256": prep.launch_sha256,
        }

    def _store_item(
        self,
        conn: sqlite3.Connection,
        prep: Prepared,
        phase: str,
        extra: Mapping[str, Any],
    ) -> None:
        """Create the item (or update the one a restart finds) and hold the claim on it."""
        cand = prep.cand
        assert self.svc.store is not None
        fields = {**self._item_fields(prep), **extra}
        if not workstore.item_exists(conn, cand.work_id):
            workstore.create_item(
                conn,
                cand.work_id,
                site=cand.site,
                key=prep.key,
                store_id=self.svc.store.store_id,
                phase=phase,
                cleanup_teardown="not_needed",
                cleanup_claim="released",
                restore_state="none",
                **fields,
            )
        else:
            workstore.update_item(
                conn,
                cand.work_id,
                key=prep.key,
                phase=phase,
                restore_state="none",
                pending_answer=None,  # an answer of ``resume`` for a job that never ran
                **fields,
            )
            # a confirmed launch record approved a run that is over: it approves no later one
            workstore.consume_confirmed_launches(conn, cand.work_id, "restart")
            # the stop that a still open ``stopped`` record belonged to is over
            pending_module.reject_stopped_records(conn, cand.work_id)
            workstore.clear_attention_reasons(
                conn, cand.work_id, ("restore_failed", "pending_expired", "job_failed")
            )
        store_claim(conn, cand.work_id, cand.claim)

    def _record_pending(self, prep: Prepared, *, escalated_by: str | None) -> StartOutput:
        """Step 8, a pending start: the item in phase ``pending`` and its record, with the claim
        held; ``post-pending`` fires; exit 13."""
        assert self.svc.store is not None and self.lease is not None
        pending_id = self._store_pending(prep, escalated_by=escalated_by)
        return self._pending_output(prep, pending_id)

    def _store_pending(
        self, prep: Prepared, *, escalated_by: str | None, supersedes: str | None = None
    ) -> str:
        """The pending start and the item in phase ``pending``, in one transaction. ``supersedes``
        (the id of the record this one replaces) is marked ``rejected`` in the same transaction,
        so a crash never leaves two open records of one item."""
        assert self.svc.store is not None and self.lease is not None
        cand = prep.cand
        expiry = durations.parse_duration(self.data["pending"]["start_expiry"])
        assert expiry is not None
        details: dict[str, Any] = {
            "changes": prep.changes[:64],
            "plans": {name: plan.summary() for name, plan in prep.plans.items() if plan},
            "overrides": self._overrides(),
            "unattended": prep.unattended,
            "previous": prep.previous,
            "intent": prep.intent,
        }
        if cand.restart:
            details["restart"] = True
        if self.origin is not None and self.origin.hint is not None and escalated_by == "ticketctl":
            details["hint"] = self.origin.hint
        summary = f"Start {prep.key} in {prep.repo} (board {prep.board_name}, mode {prep.mode})"
        starter = self.origin.actor if self.origin is not None else self.svc.actor
        with self.svc.store.transaction(self.lease) as conn:
            self._store_item(
                conn, prep, "pending", {"steps": [], "started_status": None, "job": None}
            )
            pending_id = workstore.insert_pending(
                conn,
                cand.work_id,
                action="start",
                actor=starter,
                summary=sanitize_text(summary, limit=1024),
                expires_in=expiry,
                plan_sha256=prep.plan_hashes,
                launch_sha256=prep.launch_sha256,
                details=details,
                event="started",
                rule="started",
                escalated_by=escalated_by,
            )
            if supersedes is not None:
                workstore.update_pending(
                    conn,
                    supersedes,
                    status="rejected",
                    resolved=workstore.now_ts(),
                    details={
                        **workstore.pending_details(conn, supersedes),
                        "superseded_by": pending_id,
                    },
                )
            self._enqueue_pending_hook(conn, prep, pending_id, expiry, summary, "pending")
        return pending_id

    def _enqueue_pending_hook(
        self,
        conn: sqlite3.Connection,
        prep: Prepared,
        pending_id: str,
        expiry: Any,
        summary: str,
        phase: str,
    ) -> None:
        row = conn.execute("SELECT expires FROM pending WHERE id = ?", (pending_id,)).fetchone()
        payload = build_payload(
            "post-pending",
            self._ref(prep, phase),
            pending_id=pending_id,
            action="start",
            event="started",
            summary=sanitize_text(summary, limit=1024),
            reads_third_party=False,
            tainted=False,
            expires=row[0],
            dedupe_key=pending_id,
        )
        outbox.enqueue(conn, "post-pending", payload, state_dir=self.svc.state_dir)

    def _pending_output(self, prep: Prepared, pending_id: str) -> StartOutput:
        work = self._work(prep.cand.work_id)
        record = next(r for r in work["pending_records"] if r["id"] == pending_id)
        return self._output(
            prep,
            work=work,
            claim=prep.cand.claim,
            applied=[],
            pending=record,
            job=None,
            dry_run=False,
            exit_code=13,
        )

    # --- steps 9 to 12 --------------------------------------------------------------------------

    def apply(
        self, prep: Prepared, cand: Candidate, *, pending_id: str | None = None
    ) -> StartOutput:
        """Steps 9 to 12 for a start that was confirmed (or needs no confirmation). The caller
        holds the ticket lease (``self.lease``)."""
        assert self.svc.store is not None and self.lease is not None
        token = prompt.new_run_token()
        run = _Run(token=token, steps=step_entries([w.plan for w in prep.writes]))
        self._record_intent(prep, run, pending_id)
        return self._apply_writes(prep, cand, run, pending_id)

    def _record_intent(self, prep: Prepared, run: _Run, pending_id: str | None) -> None:
        """Step 9: the write-ahead record, in one transaction."""
        assert self.svc.store is not None and self.lease is not None
        stamp = workstore.now_ts()
        prep.settings["decision_ids"] = list(self.decision_ids)  # the flags and the hooks' ids
        with self.svc.store.transaction(self.lease) as conn:
            self._store_item(
                conn,
                prep,
                "applying",
                {
                    "started_status": prep.started_status,
                    "run_started_at": stamp,
                    "run_token": run.token,
                    "settings": prep.settings,
                    "steps": run.steps,
                    "job": None,
                },
            )
            if pending_id is not None:
                workstore.update_pending(conn, pending_id, status="confirmed", resolved=stamp)

    # --- step 10: apply -------------------------------------------------------------------------

    def _apply_writes(
        self, prep: Prepared, cand: Candidate, run: _Run, pending_id: str | None
    ) -> StartOutput:
        applied: list[dict[str, Any]] = []
        warnings: list[dict[str, str]] = []
        order = [w.name for w in prep.writes]
        pos = 0
        replanned: set[str] = set()  # every write is planned again at most once
        while pos < len(order):
            write = next((w for w in prep.writes if w.name == order[pos]), None)
            if write is None:  # a re-plan found nothing left to write
                pos += 1
                continue
            first = pos == 0
            outcome = self._send_with_retry(prep, write, run)
            if outcome.kind == "done":
                self._record_write(prep, run, write, outcome, applied)
                for code in outcome.warnings:
                    warnings.append({"code": code, "message": f"ticketctl reported {code}"})
                pos += 1
                continue
            if outcome.kind == "stale" and write.name not in replanned:
                replanned.add(write.name)
                if first:
                    replanned_first = self._replan_after_stale(
                        prep, cand, run, pending_id, outcome.failure
                    )
                    if isinstance(replanned_first, StartOutput):
                        return replanned_first
                    prep = replanned_first
                    order = [w.name for w in prep.writes]
                    pos = 0
                    continue
                failed = self._replan_later_write(prep, cand, run, write, outcome)
                if failed is not None:
                    self._sprint_failed(prep, run, write, failed, applied, warnings)
                    pos += 1
                continue
            if not first:
                self._sprint_failed(prep, run, write, outcome, applied, warnings)
                pos += 1
                continue
            return self._first_write_failed(prep, cand, run, write, outcome, pending_id, applied)
        return self._enqueue(prep, cand, run, pending_id, applied, warnings)

    def _send_with_retry(self, prep: Prepared, write: Write, run: _Run) -> _WriteOutcome:
        """One write; an ``outcome_unknown`` is re-run once with the same ``--expect-plan`` (a
        landed write then answers ``unchanged``)."""
        outcome = self._send_write(prep, write)
        if outcome.kind == "unknown":
            self._mark_step(prep, run, write, "unknown")
            outcome = self._send_write(prep, write)
            if outcome.kind == "done" and outcome.status == "unchanged":
                # the plan was not empty and carried its hash: the first, unanswered, request
                # is what landed, so the write is ours and a restore must undo it
                outcome.status = "applied"
        return outcome

    def _send_write(self, prep: Prepared, write: Write) -> _WriteOutcome:
        assert self.svc.store is not None
        sha = write.plan.sha256
        args = [
            *write.args,
            "--yes",
            f"--expect-plan={sha}",
            "--actor",
            self.svc.actor,
            *self._decision_args(),
            "--json",
        ]
        try:
            attempt = Attempt.begin(
                self.svc.state_dir,
                actor=self.svc.actor,
                decision_id=list(self.decision_ids),
                target=prep.cand.work_id,
                action=write.action,
                inputs={
                    "work_id": prep.cand.work_id,
                    "event": "started",
                    "rule": "started",
                    "plan_sha256": sha,
                },
            )
        except StateError as exc:  # nothing was sent: the write must not go out unaudited
            return _WriteOutcome("audit_failed", None, failure=self._audit_failure(exc))
        try:
            result = self.svc.gateway.call("ticketctl", args, attempt=attempt, check=False)
        except LowerFailure as exc:
            unknown = exc.transient
            self._finish_attempt(
                attempt, "unknown" if unknown else "failed", None if unknown else False
            )
            kind = "unknown" if unknown else "failed"
            return _WriteOutcome(kind, attempt.attempt_id, failure=Failure.from_lower(exc))
        outcome = map_lower(result, CallContext(subject=Subject.NAMED))
        data = result.data if isinstance(result.data, dict) else {}
        if outcome.ok:
            changed = data.get("result") != "unchanged"  # pyright: ignore[reportUnknownMemberType]
            self._finish_attempt(attempt, "ok", changed)
            codes = [
                w
                for w in (data.get("warnings") or [])  # pyright: ignore[reportUnknownVariableType, reportUnknownMemberType]
                if isinstance(w, str) and w in PASS_THROUGH_WARNINGS
            ]
            return _WriteOutcome(
                "done",
                attempt.attempt_id,
                status="applied" if changed else "unchanged",
                warnings=codes,
            )
        failure = Failure.from_outcome(outcome) if outcome.error is not None else None
        lower = result.failure()
        kind = self._classify(result, outcome, lower.lower_code, lower.reason)
        audit = {"unknown": ("unknown", None), "partial": ("partial", True)}.get(kind)
        if audit is not None:
            self._finish_attempt(attempt, audit[0], audit[1])
        else:
            reason = lower.reason or lower.lower_code
            self._finish_attempt(
                attempt, "failed", False, reason if isinstance(reason, str) else None
            )
        if failure is None:  # exit 13 carries no error object
            failure = Failure.own(
                13,
                "refused",
                "a hook of ticketctl escalated the write",
                tool="ticketctl",
            )
        return _WriteOutcome(kind, attempt.attempt_id, failure=failure, outcome=outcome)

    @staticmethod
    def _audit_failure(exc: StateError) -> Failure:
        return Failure.own(
            1, "internal", "the audit log cannot be written", reason=exc.reason or "state_io"
        )

    @staticmethod
    def _classify(
        result: LowerResult, outcome: LowerOutcome, lower_code: str | None, reason: str | None
    ) -> str:
        """The row of Apply outcomes a failed write falls in."""
        code = result.exit_code
        if code == 13:
            return "escalated"
        if code == 11:
            return "vetoed"
        if code == 20:
            return (
                "stale" if (reason == "stale_ticket" or lower_code == "stale_ticket") else "refused"
            )
        if code == 12 and lower_code == "outcome_unknown":
            return "unknown"
        if code == 12 and lower_code == "partial":
            return "partial"
        return "failed" if outcome.exit_code in (12, 1) else "refused"

    @staticmethod
    def _finish_attempt(
        attempt: Attempt, result: str, changed: bool | None, reason: str | None = None
    ) -> None:
        try:
            attempt.finish(result, changed=changed, reason=reason)
        except StateError:
            pass  # a failed finish is a warning: the write stands

    def _mark_step(
        self, prep: Prepared, run: _Run, write: Write, status: str, *, attempt_id: str | None = None
    ) -> None:
        """Store the status of the steps of ``write`` (display only; restore reads the live
        ticket), and clear ``started_status`` / ``intent`` for a write that was ``unchanged``."""
        assert self.svc.store is not None and self.lease is not None
        kinds = set(write.plan.kinds)
        for entry in run.steps:
            if entry["step"] in kinds:
                entry["status"] = status
        fields: dict[str, Any] = {"steps": run.steps}
        if status == "unchanged":
            if write.name == "transition":
                fields["started_status"] = None
                prep.started_status = None
                prep.intent = {**prep.intent, "assign": False}
            else:
                prep.intent = {**prep.intent, "sprint_id": None}
            fields["intent"] = prep.intent
        if status == "applied" and write.name == "transition" and prep.started_status:
            fields["last_written_status"] = prep.started_status
        with self.svc.store.transaction(self.lease) as conn:
            workstore.update_item(conn, prep.cand.work_id, **fields)

    def _record_write(
        self,
        prep: Prepared,
        run: _Run,
        write: Write,
        outcome: _WriteOutcome,
        applied: list[dict[str, Any]],
    ) -> None:
        assert outcome.status is not None
        self._mark_step(prep, run, write, outcome.status)
        for kind in write.plan.kinds:
            if kind in ("assign", "transition", "sprint_add"):
                applied.append(
                    {"step": kind, "status": outcome.status, "attempt_id": outcome.attempt_id}
                )

    def _sprint_failed(
        self,
        prep: Prepared,
        run: _Run,
        write: Write,
        outcome: _WriteOutcome,
        applied: list[dict[str, Any]],
        warnings: list[dict[str, str]],
    ) -> None:
        """A later write failed: the transition landed, so the start goes on with a warning and
        the attention ``sprint_failed`` (detail: the lower reason)."""
        assert self.svc.store is not None and self.lease is not None
        failure = outcome.failure
        detail = {"escalated": "escalated", "vetoed": "vetoed"}.get(outcome.kind)
        if detail is None and failure is not None:
            detail = failure.reason or failure.body.get("lower_code") or failure.code
        kinds = set(write.plan.kinds)
        stored_unknown = any(e["step"] in kinds and e["status"] == "unknown" for e in run.steps)
        status = "unknown" if outcome.kind == "unknown" or stored_unknown else "failed"
        for kind in write.plan.kinds:
            applied.append({"step": kind, "status": status, "attempt_id": outcome.attempt_id})
        warnings.append({"code": "sprint_failed", "message": "the sprint write did not land"})
        for entry in run.steps:
            if entry["step"] in kinds:
                entry["status"] = status
        with self.svc.store.transaction(self.lease) as conn:
            workstore.update_item(conn, prep.cand.work_id, steps=run.steps)
            attention_store.set_attention(
                conn,
                prep.cand.work_id,
                "sprint_failed",
                detail if isinstance(detail, str) and detail else None,
                actor=self.svc.actor,
                state_dir=self.svc.state_dir,
            )

    # --- stale_ticket: re-plan once -------------------------------------------------------------

    def _replan_after_stale(
        self,
        prep: Prepared,
        cand: Candidate,
        run: _Run,
        pending_id: str | None,
        failure: Failure | None,
    ) -> Prepared | StartOutput:
        """Apply outcomes, ``stale_ticket`` on the first write: re-plan once (step 6). A human at
        a terminal is asked again; otherwise nothing landed."""
        assert self.svc.store is not None and self.lease is not None
        if self._landed(run):  # an unknown first send may have landed: never nothing-landed
            assert failure is not None
            raise self._restore(prep, "outcome_unknown", failure)
        if not (self.svc.human and self.svc.tty):
            assert failure is not None
            raise self._nothing_landed(prep, failure, pending_id)
        try:
            fresh = self.evaluate(cand, replan=True, queue_full=prep.queue_full)
        except Failure as exc:
            raise self._nothing_landed(prep, exc, pending_id) from exc
        if pending_id is not None and self._differs_from_record(fresh, pending_id):
            # a confirm never applies a plan the human did not see, not even with --yes
            return self._back_to_pending(fresh, run, pending_id, escalated_by=None)
        if fresh.plan_hashes != prep.plan_hashes:
            blocking, gate = self.run_hooks_changed(fresh, prep)
        else:
            blocking, gate = None, False
        try:
            if blocking is not None and blocking.verdict == "veto":
                raise self._veto(blocking)
            if blocking is not None:
                return self._back_to_pending(
                    fresh,
                    run,
                    pending_id,
                    escalated_by=blocking.escalated_by.hook,  # pyright: ignore[reportOptionalMemberAccess]
                )
            request = self._confirm_request(fresh, gate)
            stop = (
                self.gate_stop(fresh.writes, request)
                if fresh.plan_hashes != prep.plan_hashes
                else None
            )
            if stop is not None:
                if stop.kind == "escalate":
                    return self._back_to_pending(fresh, run, pending_id, escalated_by="ticketctl")
                raise self.gate_failure(stop)
            verdict = self.svc.confirmation.decide(request)
            if verdict is Verdict.PROCEED and matrix_row(request) == 7:
                self._renew_after_dialog(fresh.cand, release=False)
        except Failure as exc:
            raise self._nothing_landed(fresh, exc, pending_id) from exc
        if verdict is Verdict.DECLINED:
            raise self._nothing_landed(
                fresh,
                Failure.own(20, "refused", "the start was declined", reason="declined"),
                pending_id,
            )
        if verdict is Verdict.PENDING:
            return self._back_to_pending(fresh, run, pending_id, escalated_by=None)
        run.steps[:] = step_entries([w.plan for w in fresh.writes])
        with self.svc.store.transaction(self.lease) as conn:
            workstore.update_item(
                conn,
                fresh.cand.work_id,
                steps=run.steps,
                started_status=fresh.started_status,
                **{k: v for k, v in self._item_fields(fresh).items() if k != "title"},
            )
            store_claim(conn, fresh.cand.work_id, fresh.cand.claim)
        return fresh

    def _differs_from_record(self, fresh: Prepared, pending_id: str) -> bool:
        """Whether a re-plan is not what the pending record stored (the same test as ``confirm``'s
        stale check: an empty plan with the same launch summary is fine)."""
        assert self.svc.store is not None
        row = workstore.load_pending(self.svc.store.conn, pending_id)
        assert row is not None
        launch_same = fresh.launch_sha256 == row["launch_sha256"]
        if fresh.empty and launch_same:
            return False
        try:
            stored: Any = json.loads(row["plan_sha256"] or "{}")
        except ValueError as exc:
            raise StateError("state_corrupt", "the stored plan hashes are not valid") from exc
        return fresh.plan_hashes != stored or not launch_same

    def _replan_later_write(
        self,
        prep: Prepared,
        cand: Candidate,
        run: _Run,
        write: Write,
        stale: _WriteOutcome,
    ) -> _WriteOutcome | None:
        """``stale_ticket`` on a later write (the transition landed): plan that write again,
        once, against the live ticket (which shows the transition, so the checks of steps 4 and 5
        are not made again; what the transition recorded stays as it is). ``None``: the write is
        ready to be sent again (or nothing is left to write); otherwise the outcome that makes it
        a sprint failure (the read failed, or a hook the changed plan runs again refused it)."""
        assert self.svc.store is not None and self.lease is not None
        try:
            fresh = self.evaluate(cand, replan=True, only=write.name, queue_full=prep.queue_full)
        except Failure as exc:
            return _WriteOutcome("failed", stale.attempt_id, failure=exc)
        new = next((w for w in fresh.writes if w.name == write.name), None)
        if new is not None and new.plan.sha256 != write.plan.sha256:
            blocking, _ = self.run_hooks_changed(fresh, prep)
            if blocking is not None and blocking.verdict == "veto":
                return _WriteOutcome("vetoed", stale.attempt_id, failure=self._veto(blocking))
            if blocking is not None:
                return _WriteOutcome("escalated", stale.attempt_id)
        if new is None:
            self._mark_step(prep, run, write, "unchanged")  # nothing left to write
        swapped = [new if w.name == write.name else w for w in prep.writes]
        prep.writes = [w for w in swapped if w is not None]
        prep.plans[write.name] = new.plan if new is not None else None
        if new is not None:
            prep.plan_hashes[write.name] = new.plan.sha256
            with self.svc.store.transaction(self.lease) as conn:
                workstore.update_item(conn, cand.work_id, plan_sha256=prep.plan_hashes)
        return None

    def run_hooks_changed(self, fresh: Prepared, old: Prepared) -> tuple[PreResult | None, bool]:
        """Step 7 for a re-plan: ``pre-transition`` runs again only for a plan whose hash
        changed; ``pre-enqueue`` ran at step 7 and is not repeated."""
        results: list[PreResult] = []
        gates: list[bool] = []
        for write in fresh.writes:
            if old.plan_hashes.get(write.name) == write.plan.sha256:
                continue
            result = self._pre_transition(fresh, write, "applying")
            results.append(result)
            gates.append(result.gate_allows)
            if result.verdict == "veto":
                break
        for wanted in ("veto", "escalate"):
            for result in results:
                if result.verdict == wanted:
                    return result, False
        return None, bool(gates) and all(gates)

    # --- first write failures -------------------------------------------------------------------

    def _first_write_failed(
        self,
        prep: Prepared,
        cand: Candidate,
        run: _Run,
        write: Write,
        outcome: _WriteOutcome,
        pending_id: str | None,
        applied: list[dict[str, Any]],
    ) -> StartOutput:
        failure = outcome.failure
        assert failure is not None
        if outcome.kind not in ("unknown", "partial") and self._landed(run):
            # the retry after an unknown first send failed, but the first request may have landed
            raise self._restore(prep, "outcome_unknown", failure)
        if outcome.kind == "escalated":
            return self._back_to_pending(prep, run, pending_id, escalated_by="ticketctl")
        if outcome.kind in ("unknown", "partial"):
            status = "unknown" if outcome.kind == "unknown" else "failed"
            self._mark_step(prep, run, write, status)
            raise self._restore(
                prep, "outcome_unknown" if outcome.kind == "unknown" else "partial", failure
            )
        raise self._nothing_landed(prep, failure, pending_id)

    def _nothing_landed(self, prep: Prepared, failure: Failure, pending_id: str | None) -> Failure:
        """Nothing landed: one transaction releases the claim per the Claim release rules, sets
        phase ``failed`` with ``restore_state: done`` and records the error on the (already
        confirmed) pending record. The item is restartable at once."""
        assert self.svc.store is not None and self.lease is not None
        cand = prep.cand
        failure.decision = decide(
            self._failure_outcome(failure),
            auto=self.req.auto,
            transient=failure.transient,
            retryable=failure.retryable,
        )
        released = True
        if failure.reason == "claim_lost":  # the claim is not ours: nothing to release
            failure.decision = None
        elif failure.decision.mode is not ReleaseMode.NONE and self.svc.claims is not None:
            released = self.svc.claims.release(
                cand.site, cand.key, failure.decision.mode, work_id=cand.work_id
            ).gone
        reason = failure.reason if isinstance(failure.reason, str) else failure.code
        with self.svc.store.transaction(self.lease) as conn:
            if released:
                mark_released(conn, cand.work_id)
            workstore.update_item(
                conn, cand.work_id, phase="failed", restore_state="done", steps=[]
            )
            if pending_id is not None:
                workstore.update_pending(
                    conn, pending_id, details=self._with_apply_error(conn, pending_id, failure)
                )
            self._enqueue_start_failed(conn, prep, reason, "done")
        return failure

    @staticmethod
    def _with_apply_error(
        conn: sqlite3.Connection, pending_id: str, failure: Failure
    ) -> dict[str, Any]:
        details = workstore.pending_details(conn, pending_id)
        details["apply_error"] = {
            k: failure.body[k]
            for k in ("code", "message", "reason", "details", "tool", "lower_code")
            if k in failure.body
        }
        return details

    def _enqueue_start_failed(
        self, conn: sqlite3.Connection, prep: Prepared, reason: str, restore_state: str
    ) -> None:
        enqueue_start_failed(
            conn,
            self._ref(prep, "failed"),
            reason=reason,
            restore_state=restore_state,
            state_dir=self.svc.state_dir,
        )

    def _restore(self, prep: Prepared, cause: str, failure: Failure) -> Failure:
        """A failure after a write landed (or may have): the restore flow (seam, #27)."""
        decision = decide(
            Outcome.FAILURE_AFTER_WRITE,
            auto=self.req.auto,
            transient=failure.transient,
            retryable=failure.retryable,
        )
        failure.decision = decision
        result = self.svc.restorer.restore(
            RestoreRequest(
                work_id=prep.cand.work_id,
                cause=cause,
                error=failure.body,
                release=decision.mode,
                actor=self.svc.actor,
                decision_ids=tuple(self.decision_ids),
                lease=self.lease,
            )
        )
        failure.body["details"] = {**failure.body["details"], "restore": result.state}
        failure.details = failure.body["details"]
        return failure

    def _back_to_pending(
        self, prep: Prepared, run: _Run, pending_id: str | None, *, escalated_by: str | None
    ) -> StartOutput:
        """Apply outcomes, exit 13 at the first write (or a hook escalation of a re-plan): nothing
        landed; the item returns from ``applying`` to ``pending`` (steps cleared, claim held)."""
        _ = run
        new_id = self._store_pending(prep, escalated_by=escalated_by, supersedes=pending_id)
        return self._pending_output(prep, new_id)

    # --- step 11: enqueue -----------------------------------------------------------------------

    def _landed(self, run: _Run) -> bool:
        return any(entry["status"] in ("applied", "unknown") for entry in run.steps)

    def _enqueue(
        self,
        prep: Prepared,
        cand: Candidate,
        run: _Run,
        pending_id: str | None,
        applied: list[dict[str, Any]],
        warnings: list[dict[str, str]],
    ) -> StartOutput:
        assert self.svc.store is not None and self.lease is not None
        job: dict[str, Any]
        foreground = not self.data["jobs"]["enabled"]
        if foreground:
            pid = os.getpid()
            assert self.svc.leases is not None
            start = self.svc.leases.probe.start_of(pid)
            job = {
                "id": None,
                "status": "running",
                "foreground": True,
                "pid": pid,
                "pid_start": start,
            }
        else:
            job = self._add_job(prep, cand, run, pending_id, warnings)
        stamp = workstore.now_ts()
        event_key = event_key_of(self._token_of(cand.work_id))
        with self.svc.store.transaction(self.lease) as conn:
            workstore.update_item(conn, cand.work_id, phase="starting", job=job, now=stamp)
            workstore.record_event(
                conn,
                cand.work_id,
                "started",
                event_key,
                outcome="applied",
                rule="started",
                pending_id=pending_id,
                now=stamp,
            )
            payload = build_payload(
                "post-status",
                self._ref(prep, "starting"),
                event="started",
                rule="started",
                outcome="applied",
                reason=None,
                pending_id=pending_id,
                pr_ids=[],
            )
            outbox.enqueue(conn, "post-status", payload, state_dir=self.svc.state_dir)
        if foreground:
            return self._run_foreground(prep, cand, applied, warnings)
        shown = {"id": job["id"], "status": job["status"], "foreground": False}
        return self._output(
            prep,
            work=self._work(cand.work_id),
            claim=cand.claim,
            applied=applied,
            pending=None,
            job=shown,
            dry_run=False,
            warnings=warnings,
        )

    def _token_of(self, work_id: str) -> str:
        assert self.svc.store is not None
        row = self.svc.store.conn.execute(
            "SELECT run_token FROM work_items WHERE id = ?", (work_id,)
        ).fetchone()
        return str(row[0])

    def _add_job(
        self,
        prep: Prepared,
        cand: Candidate,
        run: _Run,
        pending_id: str | None,
        warnings: list[dict[str, str]],
    ) -> dict[str, Any]:
        """``jobsctl add`` with the flags of step 11; an existing job is accepted only when its
        whole object equals the one these flags create."""
        spec = self._job_spec(cand)
        jobs_dir = self.svc.state_dir / "jobs"
        try:
            os.mkdir(jobs_dir, 0o700)
        except FileExistsError:
            pass
        try:
            attempt = Attempt.begin(
                self.svc.state_dir,
                actor=self.svc.actor,
                decision_id=list(self.decision_ids),
                target=cand.work_id,
                action="enqueue",
                inputs={"work_id": cand.work_id},
            )
        except StateError as exc:  # nothing was sent
            raise self._enqueue_failed(
                prep, cand, run, pending_id, self._audit_failure(exc)
            ) from exc
        try:
            result = self.svc.gateway.call("jobsctl", spec.add_args(), attempt=attempt, check=False)
        except LowerFailure as exc:
            unknown = exc.transient
            self._finish_attempt(
                attempt, "unknown" if unknown else "failed", None if unknown else False
            )
            raise self._enqueue_failed(
                prep,
                cand,
                run,
                pending_id,
                Failure.from_lower(exc),
                uncertain="outcome_unknown" if unknown else None,
            ) from exc
        outcome = map_lower(result, CallContext(subject=Subject.OTHER))
        data = result.data if isinstance(result.data, dict) else {}
        job = data.get("job")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if not outcome.ok or not isinstance(job, dict) or not isinstance(job.get("id"), str):  # pyright: ignore[reportUnknownMemberType]
            uncertain: str | None = None
            if not outcome.ok:
                lower = result.failure()
                kind = self._classify(result, outcome, lower.lower_code, lower.reason)
                if kind == "unknown":
                    uncertain = "outcome_unknown"
                    self._finish_attempt(attempt, "unknown", None)
                elif kind == "partial":
                    uncertain = "partial"
                    self._finish_attempt(attempt, "partial", True)
                else:
                    reason = lower.reason or lower.lower_code
                    self._finish_attempt(
                        attempt, "failed", False, reason if isinstance(reason, str) else None
                    )
            else:  # ok without a job id: the job may exist
                uncertain = "outcome_unknown"
                self._finish_attempt(attempt, "unknown", None)
            failure = (
                Failure.from_outcome(outcome)
                if outcome.error is not None
                else Failure.own(
                    12,
                    "lower_failed",
                    "jobsctl printed no job",
                    tool="jobsctl",
                    details={"cause": "bad_output"},
                )
            )
            raise self._enqueue_failed(prep, cand, run, pending_id, failure, uncertain=uncertain)
        created = data.get("created") is True  # pyright: ignore[reportUnknownMemberType]
        self._finish_attempt(attempt, "ok", created)
        if not created:
            if not (ours(job) and job_matches(job, spec)):  # pyright: ignore[reportUnknownArgumentType]
                failure = Failure.own(
                    20,
                    "refused",
                    "another job holds the unique key of this ticket",
                    reason="job_key_taken",
                    details={"job_id": _shown(job.get("id"))},  # pyright: ignore[reportUnknownMemberType]
                )
                raise self._enqueue_failed(
                    prep, cand, run, pending_id, failure, cause="job_key_taken"
                )
            warnings.append({"code": "existing_job", "message": "an identical job already existed"})
        status = job.get("status")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        return {
            "id": job["id"],
            "status": status if isinstance(status, str) and status else "queued",
            "foreground": False,
        }

    def _enqueue_failed(
        self,
        prep: Prepared,
        cand: Candidate,
        run: _Run,
        pending_id: str | None,
        failure: Failure,
        *,
        cause: str = "enqueue_failed",
        uncertain: str | None = None,
    ) -> Failure:
        """The enqueue failed. ``uncertain`` (``outcome_unknown`` or ``partial``): the job may
        exist, so the restore flow runs with that cause and the claim is not released here,
        whatever the ticket writes did. Otherwise a landed write needs the restore flow and
        nothing else leaves nothing landed."""
        _ = cand
        if uncertain is not None:
            return self._restore(prep, uncertain, failure)
        if self._landed(run):
            return self._restore(prep, cause, failure)
        return self._nothing_landed(prep, failure, pending_id)

    def _run_foreground(
        self,
        prep: Prepared,
        cand: Candidate,
        applied: list[dict[str, Any]],
        warnings: list[dict[str, str]],
    ) -> StartOutput:
        """Step 11 without jobsctl (a human start): the lease is released, then the job command
        runs in the foreground (seam, #29); its exit code is the start's."""
        runner = self.svc.foreground
        assert runner is not None
        guarded_foreground(self._deliver_now)
        guarded_foreground(self._drop_lease)
        code = foreground_code(runner, cand.work_id)
        job = {"id": None, "foreground": True, "exit_code": code}
        output = self._output(
            prep,
            work=self._work(cand.work_id),
            claim=cand.claim,
            applied=applied,
            pending=None,
            job=job,
            dry_run=False,
            exit_code=code,
            warnings=warnings,
        )
        return output

    def _deliver_now(self) -> None:
        """Deliver the outbox rows before a foreground run (which may last as long as the agent)."""
        if self.svc.store is not None and self.lease is not None:
            try:
                outbox.deliver(self.svc.store, self.svc.hooks, self.lease)
            except BaseException:
                self._delivery_failed = True
                raise

    # --- output ---------------------------------------------------------------------------------

    def _work(self, work_id: str) -> dict[str, Any]:
        assert self.svc.store is not None
        store = self.svc.store
        row = workstore.load_item(store.conn, work_id)
        assert row is not None
        return render_work_item(store, store.conn, row, durations.format_ts(durations.now()))

    def _output(
        self,
        prep: Prepared,
        *,
        work: dict[str, Any] | None,
        claim: dict[str, Any] | None,
        applied: list[dict[str, Any]],
        pending: dict[str, Any] | None,
        job: dict[str, Any] | None,
        dry_run: bool,
        exit_code: int = 0,
        warnings: Sequence[Mapping[str, str]] = (),
    ) -> StartOutput:
        shown_work = None
        if work is not None:
            shown_work = {k: v for k, v in work.items() if k not in ("pending_records", "events")}
        data = {
            "work": shown_work,
            "claim": claim,
            "plans": {
                "transition": prep.plans["transition"].full() if prep.plans["transition"] else None,
                "sprint": prep.plans["sprint"].full() if prep.plans["sprint"] else None,
            },
            "applied": applied,
            "pending": pending,
            "job": job,
            "warnings": [*prep.warnings, *warnings],
            "dry_run": dry_run,
        }
        return StartOutput(exit_code, data, self._lines(prep, data, exit_code))

    def _lines(self, prep: Prepared, data: Mapping[str, Any], exit_code: int) -> list[str]:
        key = sanitize_text(prep.key, limit=64)
        if data["dry_run"]:
            head = f"would start {key} on {prep.branch} (repo {prep.repo}, base {prep.base})"
        elif exit_code == 13 and data["pending"] is not None:
            head = f"pending start {data['pending']['id']} for {key}: confirm it to apply"
        else:
            head = f"started {key} on {prep.branch} (repo {prep.repo}, base {prep.base})"
        lines = [sanitize_text(head)]
        for write in prep.writes:
            lines.append(
                sanitize_text(
                    f"  {write.action}: {write.plan.current_status or '-'} -> "
                    f"{write.plan.target_status or '-'}"
                )
            )
        if prep.empty:
            lines.append("  no ticket change is needed")
        for warning in data["warnings"]:
            lines.append(sanitize_text(f"  warning: {warning['code']}"))
        return lines


def new_services(
    *,
    config: Config,
    gateway: Gateway,
    hooks: Hooks,
    actor: str,
    tty: bool,
    state_dir: Path,
    store: Store | None,
    decision_ids: Sequence[str] = (),
    executable: Sequence[str] = (),
) -> Services:
    """The services of one invocation from its parts (``Leases`` and ``Claims`` are built from
    the store)."""
    leases = Leases(store) if store is not None else None
    claims = None
    restorer: Restorer = DeferredRestore()
    if store is not None:
        claims = Claims.from_config(config, gateway, state_dir, store.holder, actor=actor)
        claims.decision_ids = list(decision_ids)
        restorer = StoreRestorer(
            config=config, gateway=gateway, store=store, claims=claims, state_dir=state_dir
        )
    return Services(
        config=config,
        gateway=gateway,
        hooks=hooks,
        actor=actor,
        tty=tty,
        state_dir=state_dir,
        store=store,
        leases=leases,
        claims=claims,
        decision_ids=list(decision_ids),
        executable=executable,
        confirmation=TtyConfirmation(),
        restorer=restorer,
    )


__all__ = [
    "Candidate",
    "ConfigError",
    "Failure",
    "Prepared",
    "Services",
    "Start",
    "StartOutput",
    "StartRequest",
    "Write",
    "foreground_code",
    "guarded_foreground",
    "new_services",
]
