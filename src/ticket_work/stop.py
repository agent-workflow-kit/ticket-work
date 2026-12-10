"""The ``stop`` command (docs/interface.md, stop; Pending confirmations; Re-adopt and restart).

``stop KEY`` ends ticket-work's activity on a ticket at once and keeps the agent and the worktree.
Everything that can be refused is refused before anything is written, in this order: the human
actor of a dismissal (a ``merged`` or ``failed`` item), the phase, the agent (``live`` while it
runs; an agent found by adoption is stored only after the last refusal), the job (``live`` while it
runs; a foreground run whose PID cannot be verified is ``live`` too). Then, for ``starting``,
``working`` and ``in_review``, in order: (1) every open pending record of the item is closed (the
``transition`` record of the event ``stopped`` is the exception) and every ``confirmed`` ``launch``
record is consumed, so that none can approve a later run; (2) a queued or held job is canceled
(plain cancel, never ``--force``), a foreground run is signaled; (3) the claim is released
plainly; (4) the phase becomes ``stopped`` and every attention reason but ``teardown_refused`` is
cleared, with a resume answer that was never used; (5) the event ``stopped`` is evaluated once
(``rulewrite``). Each step is idempotent, so a crash at any point is repaired by running ``stop``
again, and the phase changes only in step 4: an item that was never made ``stopped`` still shows the
phase its job runs in.

A foreground run has no job id: the run is ticket-work's own process, found by the stored PID and
its start time, and signaled only when the start time still matches (never by name or pattern).
SIGTERM first (the run unwinds, stops the process group it started and leaves the item
``starting`` with its marker), then SIGKILL of that same PID after ``TERM_WAIT``: the process is
checked again right before every signal (the check and the signal are two system calls: a PID
reused in between is a residual window no check can close). A process that is a zombie (dead,
not yet reaped by its parent) is gone (the process probe reads none for it). Once the run is
ended the agent is checked again.

Two refusals cannot be known before the writes: ``jobsctl cancel`` may refuse because the job
started running after ``show`` (exit 20 ``live``), and an agent may appear while the foreground
run is signaled (exit 20 ``live``). Step 1 has run by then: the records stay closed, and running
``stop`` again completes the rest.
"""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final

from . import attention_store, durations, workstore
from .adoption import adopt
from .audit import Attempt
from .claims import ClaimError, Outcome, decide, mark_released
from .events import stopped_event
from .exits import CallContext, Subject, map_lower
from .gateway import LowerFailure
from .jobspec import ours
from .pending import PendingEnv, drop_record, end_start
from .readside import resolve_one
from .restore import JOB_ID_RE, TERMINAL_JOB_STATUSES
from .rulewrite import RuleResult, RuleWriter
from .sanitize import sanitize_text
from .start import Failure, Services, StartOutput
from .statedir import StateError

LEASE_WAIT_SECONDS: Final = 30.0
TERM_WAIT: Final = 10.0  # seconds from SIGTERM to SIGKILL of the foreground process
KILL_WAIT: Final = 5.0  # seconds from SIGKILL to giving up (exit 20 live)
POLL: Final = 0.1
ATTENTION_KEPT: Final = ("teardown_refused",)
DISMISSALS: Final = ("merged", "failed")
ACTIVE_STOPPABLE: Final = ("starting", "working", "in_review")
# an agent in any of these statuses is not running; every other status is treated as live
AGENT_NOT_RUNNING: Final = frozenset({"parked", "torn_down"})
Sleep = Callable[[float], None]


@dataclass(frozen=True)
class StopRequest:
    key: str
    dry_run: bool = False
    yes: bool = False
    config_path: str | None = None


def _refusal(reason: str, message: str, details: dict[str, Any] | None = None) -> Failure:
    return Failure.own(20, "refused", message, reason=reason, details=details)


def _json(value: Any, fallback: Any) -> Any:
    try:
        loaded = json.loads(value) if isinstance(value, str) and value else fallback
    except ValueError:
        return fallback
    return loaded


class Stop:
    def __init__(
        self, services: Services, request: StopRequest, *, sleep: Sleep = time.sleep
    ) -> None:
        assert services.store is not None
        self.svc = services
        self.req = request
        self.store = services.store
        self.conn = services.store.conn
        self.lease: Any = None
        self._sleep = sleep
        self.decision_ids: list[str] = list(services.decision_ids)
        self._agent_id: str | None = None
        self._human_exit = False

    # --- driver ---------------------------------------------------------------------------------

    def run(self) -> StartOutput:
        try:
            output = self._run()
        except Failure as exc:
            exc.after_print = self.finish
            raise
        except BaseException:
            self._drop_lease()
            raise
        output.after_print = self.finish
        return output

    def finish(self) -> None:
        """After printing: deliver the outbox rows this command wrote, then release the lease."""
        from . import outbox

        try:
            if self.lease is not None and not self.req.dry_run:
                outbox.deliver(self.store, self.svc.hooks, self.lease)
        finally:
            self._drop_lease()

    def _drop_lease(self) -> None:
        lease, self.lease = self.lease, None
        if lease is not None:
            lease.release()

    def _env(self) -> PendingEnv:
        return PendingEnv(
            self.store,
            self.svc.claims,
            self.svc.state_dir,
            self.svc.actor,
            tuple(self.decision_ids),
            gateway=self.svc.gateway,
            restorer=self.svc.restorer,
        )

    # --- the phase ------------------------------------------------------------------------------

    def _run(self) -> StartOutput:
        work_id = resolve_one(self.conn, self.req.key)
        if not self.req.dry_run:
            assert self.svc.leases is not None
            self.lease = self.svc.leases.acquire("ticket", work_id, timeout=LEASE_WAIT_SECONDS)
        item = workstore.load_item(self.conn, work_id)
        if item is None:
            raise Failure.own(10, "not_found", "no such work item")
        phase = str(item["phase"])
        if phase in DISMISSALS and not self.svc.human:
            raise Failure.own(
                2,
                "invalid_argument",
                f"stop of an item in phase {phase} needs a human actor",
                reason="human_only",
            )
        if phase == "stopped":
            return self._stopped(item)
        if phase == "pending":
            return self._pending(item)
        if phase == "applying":
            return self._applying(item)
        if phase == "merged":
            return self._merged(item)
        if phase == "failed":
            return self._dismiss(item)
        return self._active(item, exit_hint=False)

    def _stopped(self, item: sqlite3.Row) -> StartOutput:
        """Already stopped: nothing changes, except that a stop which crashed between its steps 4
        and 5 left its event reserved and not evaluated: that is finished here (once)."""
        work_id = str(item["id"])
        event = stopped_event()
        if self.req.dry_run or not workstore.reserved_event(
            self.conn, work_id, event.name, event.key
        ):
            return self._output(item, wording="already stopped")
        result = self._rule(item)
        return self._with_rule(item, result, False)

    def _pending(self, item: sqlite3.Row) -> StartOutput:
        """A pending start is rejected as ``reject`` does (claim released plainly, phase
        ``failed``)."""
        work_id = str(item["id"])
        ids = workstore.open_pending_ids(self.conn, work_id, "start")
        if self.req.dry_run:
            return self._output(item, wording="would reject")
        released = False
        for pending_id in ids:
            row = workstore.load_pending(self.conn, pending_id)
            assert row is not None
            released = end_start(self._env(), self.lease, row, status="rejected") or released
        fresh = workstore.load_item(self.conn, work_id)
        assert fresh is not None
        return self._output(fresh, released=released, wording="rejected the start")

    def _applying(self, item: sqlite3.Row) -> StartOutput:
        """``applying`` is Repair's (exit 20 ``not_active``) unless Repair left the mark that an
        agent ran or cannot be told: such an item has no way out otherwise, so a human ``stop``
        ends it (the ticket is left as it is: only a never-run start can be undone)."""
        phase = "applying"
        marked = any(
            e.get("reason") == "sync_failed"
            and isinstance(e.get("detail"), dict)
            and e["detail"].get("step") == "repair"
            and e["detail"].get("code") in ("agent_ran", "agent_unknown")
            for e in attention_store.read(self.conn, str(item["id"]))
        )
        if not marked:
            raise _refusal(
                "not_active",
                "the item is being applied; the repair step of sync handles it",
                {"phase": phase},
            )
        if not self.svc.human:
            raise Failure.own(
                2,
                "invalid_argument",
                "stop of an item that repair could not undo needs a human actor",
                reason="human_only",
            )
        return self._active(item, exit_hint=True)

    def _merged(self, item: sqlite3.Row) -> StartOutput:
        outstanding = item["cleanup_claim"] == "held" or item["cleanup_teardown"] in (
            "pending",
            "refused",
        )
        if not outstanding:
            raise _refusal(
                "not_active", "nothing is outstanding on the merged item", {"phase": "merged"}
            )
        if self.req.dry_run:
            return self._output(item, wording="would release")
        work_id = str(item["id"])
        released = self._release_claim(item)
        with self.store.transaction(self.lease) as conn:
            if released or item["cleanup_claim"] != "held":
                mark_released(conn, work_id)
            attention_store.clear_attention(conn, work_id, "teardown_refused")
            attention_store.clear_attention(conn, work_id, "rule_failed")
        fresh = workstore.load_item(self.conn, work_id)
        assert fresh is not None
        return self._output(fresh, released=released, wording="released the claim")

    def _dismiss(self, item: sqlite3.Row) -> StartOutput:
        """A ``failed`` item is dismissed: every attention reason is cleared and it is ``stopped``
        (the claim, if still held, is the claim sweep's)."""
        if self.req.dry_run:
            return self._output(item, wording="would dismiss")
        work_id = str(item["id"])
        with self.store.transaction(self.lease) as conn:
            self._finish_item(conn, work_id, keep=())
        fresh = workstore.load_item(self.conn, work_id)
        assert fresh is not None
        return self._output(fresh, wording="dismissed")

    # --- an active item -------------------------------------------------------------------------

    def _active(self, item: sqlite3.Row, *, exit_hint: bool) -> StartOutput:
        work_id = str(item["id"])
        self._human_exit = exit_hint
        agent_id, adopted = self._agent_check(item, applying=exit_hint)
        self._agent_id = agent_id
        job = self._job_checked(item)
        if self.req.dry_run:
            return self._output(item, wording="would stop")
        if adopted:  # written only now: every refusal has passed
            self._store_adopted(work_id, agent_id)
        # (1) close the open records, consume the confirmed launch records
        self._close_records(work_id)
        # (2) cancel the job, or end the foreground run
        self._end_job(item, job)
        # (3) release the claim
        released = self._release_claim(item)
        # (4) the item is stopped
        with self.store.transaction(self.lease) as conn:
            if released or item["cleanup_claim"] != "held":
                mark_released(conn, work_id)
            self._finish_item(conn, work_id, keep=ATTENTION_KEPT)
            workstore.reserve_event(conn, work_id, stopped_event().name, stopped_event().key)
        # (5) the event stopped
        fresh = workstore.load_item(self.conn, work_id)
        assert fresh is not None
        result = self._rule(fresh)
        fresh = workstore.load_item(self.conn, work_id)
        assert fresh is not None
        return self._with_rule(fresh, result, released)

    def _finish_item(
        self, conn: sqlite3.Connection, work_id: str, *, keep: tuple[str, ...]
    ) -> None:
        """Phase ``stopped``, the attention cleared (but ``keep``), the answer of a ``resume`` that
        never ran dropped."""
        for entry in attention_store.read(conn, work_id):
            reason = entry.get("reason")
            if isinstance(reason, str) and reason not in keep:
                attention_store.clear_attention(conn, work_id, reason)
        workstore.update_item(conn, work_id, phase="stopped", pending_answer=None)

    # --- refusals: the agent and the job --------------------------------------------------------

    def _call(self, tool: str, args: list[str], *, attempt: Attempt | None = None) -> Any:
        try:
            return self.svc.gateway.call(tool, args, attempt=attempt, check=False)
        except LowerFailure as exc:
            raise Failure.from_lower(exc) from exc

    def _stored_agent(self, item: sqlite3.Row) -> str | None:
        stored = _json(item["agent"], None)
        value = stored.get("id") if isinstance(stored, dict) else None
        return value if isinstance(value, str) else None

    def _agent_check(self, item: sqlite3.Row, *, applying: bool) -> tuple[str | None, bool]:
        """Refuse (exit 20 ``live``) while the agent runs. Adopts it first when no id is stored.
        Returns the agent id (or ``None``) and whether it was found by adoption (the caller stores
        it once every refusal has passed)."""
        agent_id = self._stored_agent(item)
        adopted = False
        if agent_id is None:
            found = adopt(self.svc.gateway, item)
            if found.result == "none":
                return None, False
            if found.result == "unknown":
                if found.ambiguous:
                    raise _refusal(
                        "live",
                        "several agents may belong to this ticket; stop them with agent-spawn",
                        {"cause": "ambiguous"},
                    )
                if applying:  # the human exit: an agent that cannot be told is the reason it exists
                    return None, False
                raise Failure.own(
                    12,
                    "lower_failed",
                    "the agent of the ticket could not be found out",
                    reason="adoption_unknown",
                )
            agent_id = found.agent_id
            assert agent_id is not None
            adopted = True
        self._agent_not_running(agent_id)
        return agent_id, adopted

    def _store_adopted(self, work_id: str, agent_id: str | None) -> None:
        if agent_id is None:
            return
        with self.store.transaction(self.lease) as conn:
            workstore.update_item(
                conn,
                work_id,
                agent={"id": agent_id, "status": "parked", "needs_attention": None},
            )

    def _agent_not_running(self, agent_id: str) -> None:
        result = self._call("agent-spawn", ["show", agent_id, "--json"])
        outcome = map_lower(result, CallContext(subject=Subject.STORED_AGENT))
        if result.exit_code == 10:
            return  # torn down or unknown to agent-spawn: nothing runs
        if not outcome.ok:
            raise Failure.from_outcome(outcome)
        data = result.data if isinstance(result.data, dict) else {}
        agent = data.get("agent")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if not isinstance(agent, dict) or agent.get("agent_id") != agent_id:  # pyright: ignore[reportUnknownMemberType]
            raise Failure.own(
                12,
                "lower_failed",
                "agent-spawn printed another agent than asked",
                tool="agent-spawn",
            )
        status = agent.get("status")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if status not in AGENT_NOT_RUNNING:
            if status == "tearing_down":
                message = "the agent is being torn down; stop again once the teardown ended"
            else:
                message = "the agent is live; stop it with agent-spawn stop first"
            raise _refusal("live", message, {"agent_status": sanitize_text(str(status), limit=32)})

    def _agent_recheck(self, item: sqlite3.Row) -> None:
        """After the foreground run was signaled: the same liveness check again (an agent may
        have appeared while it was ended)."""
        if self._agent_id is not None:
            self._agent_not_running(self._agent_id)
            return
        agent_id, adopted = self._agent_check(item, applying=self._human_exit)
        if adopted:
            self._agent_id = agent_id
            self._store_adopted(str(item["id"]), agent_id)

    def _job_checked(self, item: sqlite3.Row) -> dict[str, Any] | None:
        """The stored queue job when it can still be canceled; exit 20 ``live`` while it runs."""
        stored = _json(item["job"], None)
        if isinstance(stored, dict) and stored.get("foreground") is True:
            self._foreground_verifiable(stored)
            return None
        if not isinstance(stored, dict):
            return None
        job_id = stored.get("id")  # pyright: ignore[reportUnknownVariableType, reportUnknownMemberType]
        if not isinstance(job_id, str):
            return None
        if JOB_ID_RE.fullmatch(job_id) is None:
            raise StateError("state_corrupt", "the stored job id is malformed")
        result = self._call("jobsctl", ["show", job_id, "--json"])
        if result.exit_code == 10:
            return None  # a pruned job: nothing to cancel
        outcome = map_lower(result, CallContext(subject=Subject.STORED_JOB))
        if not outcome.ok:
            raise Failure.from_outcome(outcome)
        data = result.data if isinstance(result.data, dict) else None
        if data is None or data.get("id") != job_id:
            raise Failure.own(
                12, "lower_failed", "jobsctl printed another job than asked", tool="jobsctl"
            )
        status = data.get("status")
        if status in TERMINAL_JOB_STATUSES or not ours(data):
            return None  # nothing to cancel, or a job that is not ticket-work's: never touched
        if status == "running":
            raise _refusal(
                "live",
                "the job is running; stop the agent with agent-spawn stop first",
                {"job_status": "running"},
            )
        return data

    def _foreground_verifiable(self, marker: dict[str, Any]) -> None:
        """Refuse (exit 20 ``live``, cause ``unverifiable``) a foreground run that cannot be told
        from another process: no usable PID, our own PID, or a live process with no stored start
        time. Runs before anything is written (and in ``--dry-run``)."""
        pid = marker.get("pid")
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1 or pid == os.getpid():
            raise _refusal(
                "live",
                "the foreground run cannot be told from another process",
                {"cause": "unverifiable"},
            )
        if marker.get("pid_start") is None or not isinstance(marker.get("pid_start"), str):
            if self._start_of(pid) is not None:
                raise _refusal(
                    "live",
                    "the foreground run cannot be told from another process",
                    {"cause": "unverifiable"},
                )

    def _start_of(self, pid: int) -> str | None:
        """The start time of a process that is not gone. A zombie (dead, not yet reaped) is gone:
        the probe reads ``/proc/<pid>/stat`` and gives ``None`` for state ``Z`` (macOS: #42)."""
        assert self.svc.leases is not None
        return self.svc.leases.probe.start_of(pid)

    # --- step 1: the records --------------------------------------------------------------------

    def _close_records(self, work_id: str) -> None:
        env = self._env()
        for pending_id in workstore.open_pending_ids(self.conn, work_id):
            row = workstore.load_pending(self.conn, pending_id)
            if row is None or row["status"] != "open":
                continue
            if row["action"] == "transition" and row["event"] == "stopped":
                continue
            drop_record(env, self.lease, row, status="rejected", extra={"reason": "stopped"})
        with self.store.transaction(self.lease) as conn:
            workstore.consume_confirmed_launches(conn, work_id, "stopped")

    # --- step 2: the job ------------------------------------------------------------------------

    def _end_job(self, item: sqlite3.Row, job: dict[str, Any] | None) -> None:
        stored = _json(item["job"], None)
        if isinstance(stored, dict) and stored.get("foreground") is True:
            self._end_foreground(item, stored)
            return
        if job is None:
            return
        attempt = Attempt.begin(
            self.svc.state_dir,
            actor=self.svc.actor,
            decision_id=list(self.decision_ids),
            target=str(item["id"]),
            action="restore",
            inputs={"work_id": str(item["id"])},
        )
        job_id = str(job["id"])
        args = ["cancel", job_id, "--actor", self.svc.actor]
        args += [f"--decision-id={d}" for d in self.decision_ids] + ["--json"]
        try:
            result = self.svc.gateway.call("jobsctl", args, attempt=attempt, check=False)
        except LowerFailure as exc:
            _finish(attempt, "unknown" if exc.transient else "failed")
            raise Failure.from_lower(exc) from exc
        if result.exit_code == 10:
            _finish(attempt, "ok", changed=False)
            return
        outcome = map_lower(result, CallContext(subject=Subject.STORED_JOB))
        data = result.data if isinstance(result.data, dict) else {}
        if not outcome.ok:
            # a job that started running between ``show`` and here is exit 20 ``live`` of the
            # lower tool (an explicit id never lists ``refused`` entries): the error is passed on
            # and, step 1 having run, a repeated ``stop`` completes the rest
            _finish(attempt, "unknown" if outcome.transient else "failed")
            raise Failure.from_outcome(outcome)
        _finish(attempt, "ok", changed=data.get("changed") is not False)  # pyright: ignore[reportUnknownMemberType]

    def _end_foreground(self, item: sqlite3.Row, marker: dict[str, Any]) -> None:
        """Signal the foreground run: only the stored PID, only while its start time is the stored
        one (checked again before each signal), never this process, never by name."""
        pid = marker.get("pid")
        start = marker.get("pid_start")
        # ``_foreground_verifiable`` refused every PID that is not a plain, foreign process id
        assert isinstance(pid, int) and not isinstance(pid, bool) and pid > 1
        current = self._start_of(pid)
        if current is None:
            return  # the run is gone
        if not isinstance(start, str) or current != start:
            return  # another process has the PID now: not ours, never signaled
        attempt = Attempt.begin(
            self.svc.state_dir,
            actor=self.svc.actor,
            decision_id=list(self.decision_ids),
            target=str(item["id"]),
            action="restore",
            inputs={"work_id": str(item["id"])},
        )
        try:
            gone = self._signal(pid, start, signal.SIGTERM, TERM_WAIT) or self._signal(
                pid, start, signal.SIGKILL, KILL_WAIT
            )
        except BaseException:
            _finish(attempt, "failed")
            raise
        if not gone:
            _finish(attempt, "failed")
            raise _refusal("live", "the foreground run did not end", {"cause": "signal_ignored"})
        _finish(attempt, "ok", changed=True)
        self._agent_recheck(item)

    def _signal(self, pid: int, start: str, number: signal.Signals, wait: float) -> bool:
        """Send ``number`` to ``pid`` if it still has the start time ``start``; wait up to
        ``wait`` seconds for it to end. True when it is gone."""
        if self._start_of(pid) != start:
            return True  # gone, or the PID was reused: nothing to signal
        try:
            _send_signal(pid, number)
        except ProcessLookupError:
            return True
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if self._start_of(pid) != start:
                return True
            self._sleep(POLL)
        return self._start_of(pid) != start

    # --- step 3: the claim ----------------------------------------------------------------------

    def _release_claim(self, item: sqlite3.Row) -> bool:
        if item["cleanup_claim"] != "held" or self.svc.claims is None:
            return False
        try:
            return self.svc.claims.release(
                str(item["site"]),
                str(item["key"]),
                decide(Outcome.HUMAN_BEFORE_APPLY).mode,
                work_id=str(item["id"]),
            ).gone
        except ClaimError:
            return False  # cleanup.claim stays held: the claim sweep releases it

    # --- step 5: the event ----------------------------------------------------------------------

    def _rule(self, item: sqlite3.Row) -> RuleResult:
        writer = RuleWriter(self.svc, self.lease, item)
        event = stopped_event()
        rule = writer.rule_of("stopped")
        if rule is None:
            return writer.skip(event, "no_rule")
        return writer.run(event, rule, yes=self.req.yes)

    def _with_rule(self, item: sqlite3.Row, result: RuleResult, released: bool) -> StartOutput:
        if result.failure is not None:
            if result.applied:  # a write landed before the failure: the output says which
                details = {**result.failure.body.get("details", {}), "applied": result.applied}
                result.failure.body["details"] = details
                result.failure.details = details
            raise result.failure
        output = self._output(
            item,
            released=released,
            applied=result.applied,
            pending_id=result.pending_id,
            exit_code=13 if result.outcome == "pending" else 0,
            wording="stopped",
        )
        return output

    # --- output ---------------------------------------------------------------------------------

    def _output(
        self,
        item: sqlite3.Row,
        *,
        wording: str,
        released: bool = False,
        applied: list[dict[str, Any]] | None = None,
        pending_id: str | None = None,
        exit_code: int = 0,
    ) -> StartOutput:
        from .readside import pending_record
        from .readside import work_item as render_work_item

        work = render_work_item(self.store, self.conn, item, durations.format_ts(durations.now()))
        shown = {k: v for k, v in work.items() if k not in ("pending_records", "events")}
        pending = None
        if pending_id is not None:
            row = workstore.load_pending(self.conn, pending_id)
            assert row is not None
            pending = pending_record(row, durations.format_ts(durations.now()))
        data = {
            "work": shown,
            "stopped": item["phase"] == "stopped",
            "applied": applied or [],
            "pending": pending,
            "claim_released": released,
            "dry_run": self.req.dry_run,
        }
        line = sanitize_text(f"{wording} {item['key']}")
        if pending is not None:
            line = sanitize_text(f"stopped {item['key']}; pending {pending['id']}: confirm it")
        return StartOutput(exit_code, data, [line])


def _send_signal(pid: int, number: signal.Signals) -> None:
    """The one place this module signals a process (tests replace it)."""
    os.kill(pid, number)


def _finish(attempt: Attempt, result: str, *, changed: bool | None = None) -> None:
    if changed is None:
        changed = None if result == "unknown" else result == "ok"
    try:
        attempt.finish(result, changed=changed)
    except StateError:
        pass  # a failed finish is a warning: the change stands


__all__ = ["Stop", "StopRequest"]
