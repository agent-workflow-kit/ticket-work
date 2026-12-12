"""Sync step 11, Cleanup: teardown of a merged item's agent, then the plain claim release
(docs/interface.md: Teardown, Sync order, Claim release rules).

Teardown destroys a worktree and a session, so every rule here leans to refusing:

* Nothing happens until the outcome of the ``pr_merged`` event is final (applied, declined, or
  skipped for a final reason): a reserved row, an open pending record and a retry-on-change outcome
  mean the rule is outstanding, and ``cleanup.teardown`` alone never starts a teardown.
* The agent is the stored id, never a label match. It is read with ``agent-spawn show`` immediately
  before the call and must carry ``ticket=<KEY>`` and ``owner=ticket-work`` as whole labels, be of
  kind ``implement``, belong to the item's repository and hold a worktree on the item's branch. An
  agent or a job that may still run blocks the teardown; a state that cannot be read refuses it.
* The merged pull request is a ``linked`` one of the links table that landed, in the item's
  repository, from the item's branch. Its ``merged_head_sha`` (the final head, never the squash
  commit) is the one teardown gets. No such pull request, or several with different heads, refuses.
* ``--force`` is never passed. A refusal is recorded (``cleanup.teardown: refused``, attention
  ``teardown_refused``) and retried at every ``sync``; a transient failure changes nothing.
* The claim is released only after the teardown is done (or not needed), plainly, with this
  store's holder and never ``--force``: a claim that is not ours is refused by ticket-queue and
  counts as gone.

Every step is idempotent: a crash anywhere is finished by the next ``sync`` (a torn-down agent is
a tombstone that counts as done; a repeated release answers ``unchanged``).
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any, Final

from . import attention_store, rulestep, statusmap, workstore
from .adoption import AGENT_ID_RE, Adoption, adopt, branch_of, keys_of
from .attention import Trigger
from .audit import Attempt, append_log
from .claims import ClaimError, Outcome, decide, mark_released
from .gateway import LowerFailure, LowerResult
from .jobspec import ours
from .leases import Lease
from .repair import stored_agent_id, stored_job
from .restore import JOB_ID_RE
from .scope import covers
from .start import Services
from .statedir import StateError

REASON_RE: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")
SHA_RE: Final = re.compile(r"[0-9a-f]{40}")
OWNER_LABEL: Final = "owner=ticket-work"
RUNNING_AGENT: Final = frozenset({"live", "launching"})
ENDED_JOB: Final = frozenset({"done", "failed", "canceled"})
MAX_HOLDERS: Final = 16
MAX_DEPTH: Final = 4
# refusals that leave ``cleanup.teardown: pending`` (nothing was asked of agent-spawn)
PENDING_CODES: Final = frozenset({"no_matching_pr", "ambiguous_pr"})


@dataclass
class Host:
    """What ``sync`` gives the step: the ticket lease of an item (``None`` when a live process holds
    it), the stored item, the isolation of a failure (it is recorded for the step ``cleanup``), a
    mark that the item was covered, and the count of released claims."""

    lease: Callable[[str], AbstractContextManager[Lease | None]]
    load: Callable[[str], sqlite3.Row | None]
    isolated: Callable[[str], AbstractContextManager[None]]
    touch: Callable[[str], None]
    released: Callable[[], None]
    deliver: Callable[[Lease, str], None]


class _Refusal(Exception):
    """The teardown is refused or must wait: ``code`` is the closed word of ``teardown_refused``."""

    def __init__(self, code: str, holders: tuple[str, ...] = ()) -> None:
        super().__init__(code)
        self.code = code
        self.holders = holders


def settled(outcome: object, reason: object) -> bool:
    """Whether a recorded ``pr_merged`` outcome lets cleanup go on (Cleanup gating): applied, or
    declined, or skipped for a final reason. A pending record, a failure, a skip that is retried
    on change and a reserved row (no outcome) do not."""
    if outcome in ("applied", "declined"):
        return True
    return outcome == "skipped" and reason in statusmap.FINAL_SKIP_REASONS


class Cleanup:
    def __init__(self, svc: Services, host: Host) -> None:
        assert svc.store is not None and svc.claims is not None
        self.svc = svc
        self.host = host
        self.store = svc.store
        self.conn = svc.store.conn

    # --- driver ---------------------------------------------------------------------------------

    def run(self, work_ids: list[str]) -> None:
        for work_id in work_ids:
            with self.host.isolated(work_id), self.host.lease(work_id) as lease:
                if lease is not None:
                    self._item(work_id, lease)

    def _item(self, work_id: str, lease: Lease) -> None:
        item = self.host.load(work_id)
        if item is None or not covers("cleanup", str(item["phase"])):
            return
        state = str(item["cleanup_teardown"])
        outstanding = state in ("pending", "refused")
        if item["cleanup_claim"] != "held" and not outstanding:
            return
        self.host.touch(work_id)
        if not self._gate(work_id):
            return  # the rule of ``pr_merged`` is outstanding: the claim is kept and renewed
        if outstanding:
            if not rulestep.teardown_wanted(self.svc.config.data, str(item["repo"] or "")):
                self._settle(work_id, lease, "not_needed", "disabled")
            else:
                try:
                    done = self._teardown(item, lease)
                except _Refusal as refusal:
                    self._refuse(item, lease, refusal)
                    return
                if not done:
                    return
            item = self.host.load(work_id)
            if item is None:
                return
        self._release(item, lease)
        self.host.deliver(lease, work_id)

    # --- the gate -------------------------------------------------------------------------------

    def _gate(self, work_id: str) -> bool:
        rows = self.conn.execute(
            "SELECT outcome, reason FROM events WHERE work_id = ? AND event = 'pr_merged'",
            (work_id,),
        ).fetchall()
        return bool(rows) and all(settled(o, r) for o, r in rows)

    # --- the teardown ---------------------------------------------------------------------------

    def _teardown(self, item: sqlite3.Row, lease: Lease) -> bool:
        """``True`` when the agent is torn down (or none exists); a refusal raises ``_Refusal``;
        a transient failure raises ``LowerFailure`` and changes nothing."""
        work_id = str(item["id"])
        agent_id = stored_agent_id(item)
        if agent_id is None:
            if item["agent"] is not None:
                raise StateError("state_corrupt", "the stored agent is not valid")
            found: Adoption = adopt(self.svc.gateway, item)
            if found.result == "none":  # every query succeeded: there is no agent to tear down
                self._settle(work_id, lease, "done", "no_agent")
                return True
            # a stored id is never replaced by a label match, and only the stored id is acted on
            raise _Refusal("agent_unknown" if found.result == "unknown" else "agent_unstored")
        verdict, agent = self._verify(item, agent_id)
        if verdict == "gone":  # a tombstone is done whatever the job or the pull request say
            self._settle(work_id, lease, "done", "torn_down")
            return True
        self._job_ended(item)
        head = self._merged_head(item)
        if verdict != "ok":
            raise _Refusal(verdict)
        assert agent is not None
        self._call(item, lease, agent_id, head)
        return True

    def _job_ended(self, item: sqlite3.Row) -> None:
        """A job (or a foreground run) that may still run blocks the teardown."""
        job = stored_job(item)
        if job.get("foreground") is True:
            pid, start = job.get("pid"), job.get("pid_start")
            if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
                raise _Refusal("job_unknown")
            assert self.svc.leases is not None
            current = self.svc.leases.probe.start_of(pid)
            if current is not None and (start is None or current == start):
                raise _Refusal("job_live")
            return
        job_id = job.get("id")
        if job_id is None:
            return
        if not isinstance(job_id, str) or JOB_ID_RE.fullmatch(job_id) is None:
            raise _Refusal("job_unknown")
        result = self.svc.gateway.call("jobsctl", ["show", job_id, "--json"], check=False)
        if result.exit_code == 10:
            return  # a pruned job cannot run
        data = result.data if isinstance(result.data, dict) else {}
        status = data.get("status")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if result.exit_code != 0 or data.get("id") != job_id or not isinstance(status, str):  # pyright: ignore[reportUnknownMemberType]
            raise _Refusal("job_unknown")
        if not ours(data):  # pyright: ignore[reportUnknownArgumentType]
            raise _Refusal("job_unknown")
        if status not in ENDED_JOB:  # queued, running, held or a status that is not known
            raise _Refusal("job_live")

    def _merged_head(self, item: sqlite3.Row) -> str:
        """The ``merged_head_sha`` of the one landed pull request of the item's repository and
        branch."""
        work_id = str(item["id"])
        cursor = self.conn.execute("SELECT * FROM links WHERE work_id = ?", (work_id,))
        cursor.row_factory = sqlite3.Row
        rows = cursor.fetchall()
        base = item["base"] if isinstance(item["base"], str) else None
        landed = rulestep.landed_pr_ids(rows, base)
        repo = str(item["repo"] or "").lower()
        branch = item["branch"]
        heads: set[str] = set()
        for row in rows:
            if str(row["pr_id"]) not in landed:
                continue
            facts = _facts(row["facts"])
            sha = facts.get("merged_head_sha")
            shown = row["repo_display"]
            if (
                facts.get("state") == "merged"
                and isinstance(branch, str)
                and facts.get("head_ref") == branch
                and isinstance(shown, str)
                and shown.lower() == repo != ""
                and isinstance(sha, str)
                and SHA_RE.fullmatch(sha) is not None
            ):
                heads.add(sha)
        if not heads:
            raise _Refusal("no_matching_pr")
        if len(heads) > 1:
            raise _Refusal("ambiguous_pr")
        return next(iter(heads))

    def _verify(self, item: sqlite3.Row, agent_id: str) -> tuple[str, dict[str, Any] | None]:
        """Read the stored agent and check it is ours. ``(verdict, agent)``: ``ok``, ``gone`` (a
        tombstone), or a refusal code (``live``, ``agent_mismatch``, ``agent_unknown``)."""
        result = self.svc.gateway.call("agent-spawn", ["show", agent_id, "--json"], check=False)
        if result.exit_code == 10:
            status = _status_of(result)
            if status == "torn_down":
                return "gone", None
            if status == "tearing_down":  # an interrupted teardown of our own agent: continue it
                return "ok", {}
            return "agent_unknown", None
        if result.exit_code != 0:
            raise result.failure()
        data = result.data if isinstance(result.data, dict) else {}
        agent = data.get("agent")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if not isinstance(agent, dict) or agent.get("agent_id") != agent_id:  # pyright: ignore[reportUnknownMemberType]
            return "agent_unknown", None
        agent_view: dict[str, Any] = agent  # pyright: ignore[reportUnknownVariableType]
        status = agent_view.get("status")
        if status == "torn_down":
            return "gone", None
        if status in RUNNING_AGENT:
            return "live", agent_view
        if status not in ("parked", "tearing_down"):
            return "agent_unknown", None
        labels = agent_view.get("labels")
        wanted = [f"ticket={key}" for key in keys_of(item)]
        carried = isinstance(labels, list) and OWNER_LABEL in labels  # pyright: ignore[reportUnknownVariableType]
        ticket = isinstance(labels, list) and any(w in labels for w in wanted)  # pyright: ignore[reportUnknownVariableType]
        repo = agent_view.get("repo")
        if not (
            carried
            and ticket
            and agent_view.get("kind") == "implement"
            and isinstance(repo, str)
            and repo == item["repo"]
        ):
            return "agent_mismatch", agent_view
        worktree = agent_view.get("worktree")
        if isinstance(worktree, dict):
            record = worktree.get("record_id")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            if not isinstance(record, str) or not re.fullmatch(r"wt-[a-z2-7]{8}", record):
                return "agent_unknown", agent_view
            found = branch_of(self.svc.gateway, record)
            if found is None:
                return "agent_unknown", agent_view
            if found != item["branch"]:
                return "agent_mismatch", agent_view
        return "ok", agent_view

    def _call(self, item: sqlite3.Row, lease: Lease, agent_id: str, head: str) -> None:
        work_id = str(item["id"])
        args = ["teardown", agent_id, f"--merged-head={head}", "--actor", self.svc.actor]
        args += [f"--decision-id={d}" for d in self.svc.decision_ids] + ["--json"]
        attempt = Attempt.begin(
            self.svc.state_dir,
            actor=self.svc.actor,
            decision_id=list(self.svc.decision_ids),
            target=work_id,
            action="teardown",
            inputs={"work_id": work_id},
        )
        try:
            result = self.svc.gateway.call("agent-spawn", args, attempt=attempt, check=False)
        except LowerFailure as exc:
            _finish(attempt, "unknown" if exc.transient else "failed")
            raise
        if result.exit_code == 0:
            data = result.data if isinstance(result.data, dict) else {}
            agent = data.get("agent")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            if (
                not isinstance(agent, dict)
                or agent.get("agent_id") != agent_id  # pyright: ignore[reportUnknownMemberType]
                or agent.get("status") != "torn_down"  # pyright: ignore[reportUnknownMemberType]
            ):
                _finish(attempt, "unknown")
                raise LowerFailure(
                    code="lower_failed",
                    message="agent-spawn printed another answer than a tombstone",
                    tool="agent-spawn",
                    reason="bad_output",
                    transient=True,
                )
            _finish(attempt, "ok", changed=True)
            self._settle(work_id, lease, "done", "torn_down")
            return
        if result.exit_code == 10 and _status_of(result) == "torn_down":
            _finish(attempt, "ok", changed=False)
            self._settle(work_id, lease, "done", "torn_down")
            return
        failure = result.failure()
        code = _refusal_code(result, failure)
        if code is None:
            _finish(attempt, "unknown" if failure.transient else "failed")
            raise failure
        _finish(
            attempt, "failed", changed=False, reason=code if REASON_RE.fullmatch(code) else None
        )
        raise _Refusal(code, _holders(failure.lower_error))

    # --- what a result is stored as -------------------------------------------------------------

    def _settle(self, work_id: str, lease: Lease, state: str, reason: str) -> None:
        """``cleanup.teardown`` is ``done`` or ``not_needed`` and a refusal is over."""
        with self.store.transaction(lease) as conn:
            workstore.update_item(conn, work_id, cleanup_teardown=state)
            attention_store.clear_on(conn, work_id, Trigger.TEARDOWN_DONE)
        self._log(work_id, "done" if state == "done" else "skipped", reason)

    def _refuse(self, item: sqlite3.Row, lease: Lease, refusal: _Refusal) -> None:
        work_id = str(item["id"])
        state = "pending" if refusal.code in PENDING_CODES else "refused"
        detail: dict[str, Any] = {"code": refusal.code}
        if refusal.holders:
            detail["holders"] = list(refusal.holders)
        before = {e["reason"]: e["detail"] for e in attention_store.read(self.conn, work_id)}
        with self.store.transaction(lease) as conn:
            if item["cleanup_teardown"] != state:
                workstore.update_item(conn, work_id, cleanup_teardown=state)
            attention_store.set_attention(
                conn,
                work_id,
                "teardown_refused",
                detail,
                actor=self.svc.actor,
                state_dir=self.svc.state_dir,
            )
        self.host.deliver(lease, work_id)
        if before.get("teardown_refused") != detail or item["cleanup_teardown"] != state:
            self._log(work_id, "refused", refusal.code)

    def _log(self, work_id: str, outcome: str, reason: str) -> None:
        append_log(
            self.svc.state_dir,
            {
                "event": "teardown",
                "actor": self.svc.actor,
                "decision_ids": list(self.svc.decision_ids),
                "work_id": work_id,
                "outcome": outcome,
                "reason": reason if REASON_RE.fullmatch(reason) else None,
            },
        )

    # --- the claim ------------------------------------------------------------------------------

    def _release(self, item: sqlite3.Row, lease: Lease) -> None:
        """The plain release (Claim release rules): after the teardown, with this store's holder,
        never ``--force``. A claim that is not ours is refused by ticket-queue and counts as gone;
        a release that failed leaves ``cleanup.claim: held`` for the next ``sync``."""
        if item["cleanup_claim"] != "held":
            return
        work_id = str(item["id"])
        assert self.svc.claims is not None
        try:
            result = self.svc.claims.release(
                str(item["site"]),
                str(item["key"]),
                decide(Outcome.CLEANUP_DONE).mode,
                work_id=work_id,
            )
        except ClaimError as exc:
            raise StateError("state_invalid", f"the claim cannot be released: {exc}") from exc
        if not result.gone:
            raise LowerFailure(
                code="lower_failed",
                message="the claim could not be released",
                tool="ticket-queue",
                reason="release_failed",
                transient=True,
            )
        with self.store.transaction(lease) as conn:
            mark_released(conn, work_id)
        self.host.released()


def _facts(text: object) -> dict[str, Any]:
    if not isinstance(text, str):
        return {}
    try:
        value = json.loads(text)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}  # pyright: ignore[reportUnknownVariableType]


def _status_of(result: LowerResult) -> object:
    """``details.status`` of the error of an exit 10 (``torn_down``, ``tearing_down``, ...)."""
    lower = result.failure().lower_error
    details = lower.get("details") if isinstance(lower, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    return details.get("status") if isinstance(details, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]


def _refusal_code(result: LowerResult, failure: LowerFailure) -> str | None:
    """The word of ``teardown_refused`` for a failed ``teardown``: the lower reason of a refusal
    (exit 20), ``vetoed`` or ``escalated`` for a pre-teardown hook (exit 11, 13), ``partial`` for a
    teardown that stopped half way (exit 12). ``None``: not a refusal (a transient failure)."""
    if result.exit_code == 20:
        reason = failure.reason
        return reason if reason is not None and REASON_RE.fullmatch(reason) else "refused"
    if result.exit_code == 11:
        return "vetoed"
    if result.exit_code == 13:
        return "escalated"
    if result.exit_code == 12 and failure.lower_code == "partial":
        return "partial"
    return None


def _holders(lower: object, depth: int = 0) -> tuple[str, ...]:
    """The agent ids a ``held`` refusal names (a ``holders`` list anywhere in the lower error)."""
    found: list[str] = []
    if depth > MAX_DEPTH:
        return ()
    if isinstance(lower, dict):
        for key, value in lower.items():  # pyright: ignore[reportUnknownVariableType]
            if key == "holders" and isinstance(value, list):
                found += [
                    v  # pyright: ignore[reportUnknownVariableType]
                    for v in value  # pyright: ignore[reportUnknownVariableType]
                    if isinstance(v, str) and AGENT_ID_RE.fullmatch(v)
                ]
            else:
                found += _holders(value, depth + 1)
    elif isinstance(lower, list):
        for value in lower:  # pyright: ignore[reportUnknownVariableType]
            found += _holders(value, depth + 1)
    return tuple(sorted(set(found)))[:MAX_HOLDERS]


def _finish(
    attempt: Attempt, result: str, *, changed: bool | None = None, reason: str | None = None
) -> None:
    if changed is None:
        changed = None if result == "unknown" else result == "ok"
    try:
        attempt.finish(result, changed=changed, reason=reason)
    except StateError:
        pass  # a failed finish is a warning: the change stands


__all__ = ["Cleanup", "Host", "settled"]
