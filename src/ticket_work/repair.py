"""The Repair step of ``sync`` (docs/interface.md, Sync order step 3; Restore; Job command (18)).

Repair finds what a crash left half done and finishes or undoes it. It never decides from stored
step statuses and never guesses: every undo goes through ``restore.StoreRestorer.restore`` (which
compares the live ticket first), and every path that would undo a start needs the agent state
``never_ran`` (``adoption.agent_state``: proof, else leave the item alone).

What it repairs, one work item at a time and under that item's ticket lease (a lease held by a
live process skips the item until the next ``sync``; the lease of a dead process is taken):

1. ``applying`` (a start that crashed or was deferred, also a ``confirmed`` start record whose
   write-ahead data is all that is left): once ``updated`` is older than ``claim.orphan_after``,
   the restore flow with the cause ``repair`` and the plain release of ticket-work's own crash.
   A restore that defers (D-39: it could not compare) leaves the item ``applying`` with its claim;
   Repair counts the deferrals in the store (``meta``), sets the attention ``sync_failed`` (step
   ``repair``, code ``restore_deferred``) from the ``DEFERRAL_LIMIT``-th deferral on, and clears
   both when the restore ends.
2. ``starting`` with a foreground marker whose process is gone (a dead PID, or the same PID with
   another start time: PID reuse): the restore flow when the agent state is ``never_ran``. A
   marker whose process is alive is never touched. An agent that ran, or whose state is unknown,
   leaves the item alone: the attention ``job_failed`` for such a dead run belongs to the Jobs step
   of ``sync``.
3. A ``confirmed`` ``launch`` record whose held job was never retried (``confirm`` marks the record
   before ``jobsctl retry``, so a crash in between leaves the pair): ``jobsctl retry <id>
   --attempt N`` with the attempt the record stored, after the claim was renewed and with no
   ``ticket_diverged``. A retry that did land (the attempt moved on) is not repeated: the job is
   not held at that attempt any more, and jobsctl answers a stale ``--attempt`` with ``changed:
   false``. A lost claim or a diverged ticket retries nothing (``claim_lost``,
   ``ticket_diverged`` in the report): ``sync`` and ``stop`` decide.

The orphan sweep for keyless claims (a hard kill or a signal between ``next --claim`` and the stored
item) is ``claims.run_step``: it is the only thing that releases such a claim, and ``sync`` runs it
as step 4.

Every run first sweeps what a crash or another exit left behind: the deferral counts, and the
``repair`` marks, of items that are no longer ``applying`` or ``starting``. After every item the
outbox is delivered while the lease is still held.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Final

from . import attention_store, durations, outbox, workstore
from .adoption import AGENT_ID_RE, agent_state
from .attention import AttentionError
from .audit import Attempt
from .claims import ClaimError, Outcome, decide, parse_ts, store_claim
from .exits import CallContext, Subject, map_lower
from .gateway import LowerFailure
from .launchpending import LAUNCH_PHASES, reject_lost_claim
from .leases import Lease
from .pending import PendingEnv
from .restore import JOB_ID_RE
from .sanitize import sanitize_text
from .start import Failure, Services
from .startseams import RestoreRequest
from .statedir import StateError

# The deferral count at which a restore that keeps deferring becomes visible (attention).
DEFERRAL_LIMIT: Final = 3
DEFERRAL_META: Final = "repair_deferrals:"
DEFERRED_DETAIL: Final = {"step": "repair", "code": "restore_deferred"}
# the lower reasons of a refused renewal that prove the claim is somebody else's or over (the
# ticket is claimed by another holder, done, gone, skipped or hidden); any other refusal (a lapsed
# claim: ``not_held``) leaves the decision to ``sync``, which can take the claim again
NOT_OURS_REASONS: Final = frozenset({"claimed", "done", "gone", "skipped", "hidden"})
LIVE_PHASES: Final = frozenset({"applying", "starting"})  # where a count or a mark can be due


def _is_repair_detail(detail: Any) -> bool:
    return isinstance(detail, dict) and detail.get("step") == "repair"  # pyright: ignore[reportUnknownMemberType]


def _has_repair_mark(raw: Any) -> bool:
    return isinstance(raw, str) and '"repair"' in raw


@dataclass
class RepairReport:
    """What one run did, by work id. ``errors`` are ``{work_id, code, message}``; a failed item
    does not stop the others."""

    restored: list[str] = field(default_factory=lambda: [])
    failed: list[str] = field(default_factory=lambda: [])  # the restore ran and ended ``failed``
    deferred: list[str] = field(default_factory=lambda: [])
    escalated: list[str] = field(default_factory=lambda: [])
    retried: list[str] = field(default_factory=lambda: [])
    left: list[str] = field(default_factory=lambda: [])
    claim_lost: list[str] = field(default_factory=lambda: [])  # a held job not retried: its claim
    ticket_diverged: list[str] = field(default_factory=lambda: [])  # ... or its ticket diverged
    canceled: list[str] = field(default_factory=lambda: [])  # ... and provably not ours: canceled
    busy: list[str] = field(default_factory=lambda: [])
    errors: list[dict[str, str]] = field(default_factory=lambda: [])

    def error(self, work_id: str, code: str, message: str) -> None:
        self.errors.append({"work_id": work_id, "code": code, "message": sanitize_text(message)})


def _json(value: Any) -> Any:
    try:
        return json.loads(value) if isinstance(value, str) else None
    except ValueError:
        return None


def stored_job(item: sqlite3.Row) -> dict[str, Any]:
    found = _json(item["job"])
    return found if isinstance(found, dict) else {}  # pyright: ignore[reportUnknownVariableType]


def stored_agent_id(item: sqlite3.Row) -> str | None:
    found = _json(item["agent"])
    value = found.get("id") if isinstance(found, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    return value if isinstance(value, str) and AGENT_ID_RE.fullmatch(value) else None


class Repair:
    """Run the three repairs. ``services`` supplies the store, the leases, the gateway, the
    restorer (``restore.StoreRestorer``) and the actor of the ``sync``."""

    def __init__(self, services: Services) -> None:
        assert services.store is not None and services.leases is not None
        assert services.claims is not None
        self.svc = services
        self.store = services.store
        self.leases = services.leases
        self.report = RepairReport()

    # --- driver ---------------------------------------------------------------------------------

    def run(self, work_id: str | None = None) -> RepairReport:
        """Repair every candidate (or only ``work_id``). Safe to run any number of times: a second
        run over a repaired store changes nothing."""
        if work_id is None:  # ``sync KEY`` never takes a sweep that belongs to no item
            try:
                self._sweep()
            except Exception:  # the sweep is housekeeping: the items are still repaired
                self.report.error("", "repair_failed", "the sweep raised")
        for candidate in self._candidates(work_id):
            self._item(candidate)
        return self.report

    def _sweep(self) -> None:
        """Remove the deferral counts and the ``repair`` marks of items that are not ``applying``
        or ``starting`` (any more): the restore ended another way, or a crash came between the
        restore and its cleanup. Each item is taken under its lease without waiting."""
        conn = self.store.conn
        stale: list[str] = []
        for (key,) in conn.execute(
            "SELECT key FROM meta WHERE substr(key, 1, ?) = ?",
            (len(DEFERRAL_META), DEFERRAL_META),
        ).fetchall():
            work_id = str(key)[len(DEFERRAL_META) :]
            row = conn.execute("SELECT phase FROM work_items WHERE id = ?", (work_id,)).fetchone()
            if row is None or row[0] not in LIVE_PHASES:
                stale.append(work_id)
        for work_id, phase, raw in conn.execute(
            "SELECT id, phase, attention FROM work_items WHERE attention LIKE '%sync_failed%'"
        ).fetchall():
            if phase not in LIVE_PHASES and _has_repair_mark(raw) and work_id not in stale:
                stale.append(str(work_id))
        for work_id in stale:
            try:
                lease = self.leases.acquire("ticket", work_id, timeout=0.0)
            except StateError:
                continue  # busy or unreadable: the next run looks again
            with lease:
                try:
                    self._forget(work_id, lease)
                except (StateError, AttentionError) as exc:
                    self.report.error(work_id, _code(exc), str(exc))
                except Exception as exc:  # one item must not stop the others
                    self.report.error(
                        work_id, "repair_failed", f"the sweep raised {type(exc).__name__}"
                    )
                finally:
                    self._deliver(work_id, lease)

    def _forget(self, work_id: str, lease: Lease) -> None:
        item = workstore.load_item(self.store.conn, work_id)
        if item is not None and item["phase"] in LIVE_PHASES:
            return  # it came back to work under us
        with self.store.transaction(lease) as conn:
            conn.execute("DELETE FROM meta WHERE key = ?", (DEFERRAL_META + work_id,))
            if item is not None:
                self._clear_marks(conn, work_id)

    @staticmethod
    def _clear_marks(conn: sqlite3.Connection, work_id: str) -> None:
        """Clear the ``sync_failed`` attention of the step ``repair`` (never another step's)."""
        marked = [
            e
            for e in attention_store.read(conn, work_id)
            if e["reason"] == "sync_failed" and _is_repair_detail(e["detail"])
        ]
        if marked:
            attention_store.clear_attention(conn, work_id, "sync_failed")

    def _candidates(self, work_id: str | None) -> list[str]:
        sql = (
            "SELECT id FROM work_items WHERE (phase = 'applying' "
            "OR (phase = 'starting' AND json_extract(job, '$.foreground') = 1) "
            "OR (phase IN ('starting', 'working', 'in_review') AND EXISTS ("
            "SELECT 1 FROM pending p WHERE p.work_id = work_items.id "
            "AND p.action = 'launch' AND p.status = 'confirmed')))"
        )
        args: tuple[str, ...] = ()
        if work_id is not None:
            sql += " AND id = ?"
            args = (work_id,)
        return [r[0] for r in self.store.conn.execute(sql + " ORDER BY id", args)]

    def _item(self, work_id: str) -> None:
        try:
            lease = self.leases.acquire("ticket", work_id, timeout=0.0)
        except StateError as exc:
            if exc.reason == "busy":
                self.report.busy.append(work_id)
            else:
                self.report.error(work_id, exc.reason, "the ticket lease could not be taken")
            return
        with lease:
            try:
                self._repair(work_id, lease)
            except (LowerFailure, Failure) as exc:
                self.report.error(work_id, _code(exc), "a lower tool failed")
            except (StateError, AttentionError, ClaimError) as exc:
                self.report.error(work_id, _code(exc), str(exc))
            except Exception as exc:  # one item must not stop the others
                self.report.error(
                    work_id, "repair_failed", f"the repair raised {type(exc).__name__}"
                )
            finally:
                self._deliver(work_id, lease)

    def _deliver(self, work_id: str, lease: Lease) -> None:
        try:
            outbox.deliver(self.store, self.svc.hooks, lease)
        except StateError as exc:
            self.report.error(work_id, exc.reason, "the outbox could not be delivered")

    def _repair(self, work_id: str, lease: Lease) -> None:
        item = workstore.load_item(self.store.conn, work_id)  # the state under the lease
        if item is None:
            return
        if item["phase"] == "applying":
            self._applying(item, lease)
        elif item["phase"] == "starting" and stored_job(item).get("foreground") is True:
            self._foreground(item, lease)
        item = workstore.load_item(self.store.conn, work_id)
        if item is not None and item["phase"] in LAUNCH_PHASES:
            self._confirmed_launch(item, lease)

    # --- applying -------------------------------------------------------------------------------

    def _applying(self, item: sqlite3.Row, lease: Lease) -> None:
        work_id = str(item["id"])
        assert self.svc.claims is not None
        updated = parse_ts(item["updated"])
        if updated is None or durations.now() - updated <= self.svc.claims.orphan_after:
            self.report.left.append(work_id)  # still young (or unreadable): its writer may live
            return
        self._restore_if_never_ran(item, lease)

    # --- a foreground run whose process is gone -------------------------------------------------

    def _foreground(self, item: sqlite3.Row, lease: Lease) -> None:
        work_id = str(item["id"])
        marker = stored_job(item)
        pid, start = marker.get("pid"), marker.get("pid_start")
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            self.report.left.append(work_id)  # no process to judge by: never guess
            return
        if not isinstance(start, (str, type(None))):
            self.report.left.append(work_id)
            return
        current = self.leases.probe.start_of(pid)
        if current is not None and (start is None or current == start):
            self.report.left.append(work_id)  # the process is alive (same start time)
            return
        self._restore_if_never_ran(item, lease)

    # --- the restore ----------------------------------------------------------------------------

    def _restore_if_never_ran(self, item: sqlite3.Row, lease: Lease) -> None:
        """The agent state decides: only ``never_ran`` (proven) is restored. Anything else is left
        alone, with a visible mark for an item that is still ``applying`` (nothing else would show
        it)."""
        work_id = str(item["id"])
        state = agent_state(self.svc.gateway, item, stored_agent_id(item))
        if state != "never_ran":
            self.report.left.append(work_id)
            if item["phase"] == "applying":
                self._mark(lease, work_id, f"agent_{state}")
            return
        decision = decide(Outcome.FAILURE_AFTER_WRITE, own_crash=True)
        result = self.svc.restorer.restore(
            RestoreRequest(
                work_id=work_id,
                cause="repair",
                error={},
                release=decision.mode,
                actor=self.svc.actor,
                decision_ids=tuple(self.svc.decision_ids),
                lease=lease,
            )
        )
        if result.state == "deferred":
            self._deferred(work_id, lease)
        else:
            (self.report.failed if result.state == "failed" else self.report.restored).append(
                work_id
            )
            self._settled(work_id, lease)

    @staticmethod
    def _updated(conn: sqlite3.Connection, work_id: str) -> Any:
        row = conn.execute("SELECT updated FROM work_items WHERE id = ?", (work_id,)).fetchone()
        return None if row is None else row[0]

    @staticmethod
    def _keep(conn: sqlite3.Connection, work_id: str, updated: Any) -> None:
        """Repair's own marks must not make the item look young again: the age of ``updated``
        is what lets the next ``sync`` retry it."""
        if updated is not None:
            conn.execute("UPDATE work_items SET updated = ? WHERE id = ?", (updated, work_id))

    def _mark(self, lease: Lease, work_id: str, code: str) -> None:
        with self.store.transaction(lease) as conn:
            before = self._updated(conn, work_id)
            attention_store.set_attention(
                conn,
                work_id,
                "sync_failed",
                {"step": "repair", "code": code},
                actor=self.svc.actor,
                state_dir=self.svc.state_dir,
            )
            self._keep(conn, work_id, before)

    def _deferred(self, work_id: str, lease: Lease) -> None:
        """Count the deferral; from the ``DEFERRAL_LIMIT``-th on the item shows ``sync_failed``."""
        self.report.deferred.append(work_id)
        name = DEFERRAL_META + work_id
        with self.store.transaction(lease) as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (name,)).fetchone()
            try:
                count = int(row[0]) + 1 if row is not None else 1
            except ValueError:
                count = 1
            conn.execute(
                "INSERT INTO meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (name, str(count)),
            )
            if count >= DEFERRAL_LIMIT:
                before = self._updated(conn, work_id)
                attention_store.set_attention(
                    conn,
                    work_id,
                    "sync_failed",
                    DEFERRED_DETAIL,
                    actor=self.svc.actor,
                    state_dir=self.svc.state_dir,
                )
                self._keep(conn, work_id, before)
                if work_id not in self.report.escalated:
                    self.report.escalated.append(work_id)

    def _settled(self, work_id: str, lease: Lease) -> None:
        """The restore ended: forget the deferrals and clear the marks Repair set (a deferral, an
        agent that ran or whose state was unknown)."""
        with self.store.transaction(lease) as conn:
            conn.execute("DELETE FROM meta WHERE key = ?", (DEFERRAL_META + work_id,))
            self._clear_marks(conn, work_id)

    # --- a confirmed launch record and a held job ------------------------------------------------

    def _confirmed_launch(self, item: sqlite3.Row, lease: Lease) -> None:
        """``confirm`` marked the record ``confirmed`` and crashed before ``jobsctl retry``: the
        job is still held at the attempt the record stored. Retry it with that attempt."""
        work_id = str(item["id"])
        conn = self.store.conn
        if workstore.open_pending_ids(conn, work_id, "launch"):
            return  # a newer escalation awaits a human: it decides
        job_id = stored_job(item).get("id")
        if not isinstance(job_id, str) or JOB_ID_RE.fullmatch(job_id) is None:
            return
        row = conn.execute(
            "SELECT id, details FROM pending WHERE work_id = ? AND action = 'launch' "
            "AND status = 'confirmed' ORDER BY created DESC, id LIMIT 1",
            (work_id,),
        ).fetchone()
        if row is None:
            return
        details = _json(row[1])
        if not isinstance(details, dict):
            return
        recorded: Any = details.get("attempt")  # pyright: ignore[reportUnknownMemberType]
        if (
            details.get("job_id") != job_id  # pyright: ignore[reportUnknownMemberType]
            or details.get("consumed")  # pyright: ignore[reportUnknownMemberType]
            or isinstance(recorded, bool)
            or not isinstance(recorded, int)
        ):
            return
        shown = self.svc.gateway.call("jobsctl", ["show", job_id, "--json"], check=False)
        outcome = map_lower(shown, CallContext(subject=Subject.STORED_JOB))
        job = shown.data if isinstance(shown.data, dict) else {}
        if not outcome.ok:
            if shown.exit_code != 10:  # a failed read: the next sync looks again
                self.report.error(work_id, "job_unreadable", "the held job could not be read")
            return
        labels = job.get("labels")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if (
            job.get("id") != job_id  # pyright: ignore[reportUnknownMemberType]
            or job.get("status") != "held"  # pyright: ignore[reportUnknownMemberType]
            or job.get("attempt") != recorded  # pyright: ignore[reportUnknownMemberType]
            or not isinstance(labels, list)
            or "owner=ticket-work" not in labels  # pyright: ignore[reportUnknownVariableType]
        ):
            return  # not held at that attempt: the retry landed, or the job moved on
        blocked = self._claim_blocks(item, lease)
        if blocked is not None:
            if blocked != "unproven":
                self._cancel_not_ours(item, lease, str(row[0]))
            return
        self._retry(item, lease, str(row[0]), job_id, recorded)

    def _claim_blocks(self, item: sqlite3.Row, lease: Lease) -> str | None:
        """The claim must be ours and renewable, and the ticket must not have diverged, before a
        held job is retried (``confirm`` checks both before its own retry). A refusal of the
        renewal is ``claim_lost`` and Repair never takes a new claim; a diverged ticket, a lost
        claim and an unanswered renewal retry nothing and leave the record ``confirmed``.

        ``None``: retry. Otherwise the job is not retried: ``unproven`` when nothing proves the
        claim is not ours (an unanswered renewal, a lapsed claim: ``sync`` decides), else the proof
        (``ticket_diverged`` or the lower reason of the refusal), after which the caller cancels
        the held job (``_cancel_not_ours``)."""
        work_id = str(item["id"])
        if any(
            e.get("reason") == "ticket_diverged"
            for e in attention_store.read(self.store.conn, work_id)
        ):
            self.report.ticket_diverged.append(work_id)
            return "ticket_diverged"
        assert self.svc.claims is not None
        try:
            result = self.svc.claims.claim(
                str(item["site"]), str(item["key"]), renew=True, work_id=work_id
            )
        except ClaimError as exc:
            self.report.error(work_id, "claim_failed", str(exc))
            return "unproven"
        if result.status == "refused":
            self.report.claim_lost.append(work_id)
            return result.reason if result.reason in NOT_OURS_REASONS else "unproven"
        if not result.held or result.claim is None:
            self.report.error(work_id, "claim_unresolved", "the claim could not be confirmed")
            return "unproven"
        with self.store.transaction(lease) as conn:
            store_claim(conn, work_id, result.claim)
        return None

    def _cancel_not_ours(self, item: sqlite3.Row, lease: Lease, pending_id: str) -> None:
        """The claim is provably not ours: a held job that waits for a confirmation must not run
        against a ticket somebody else holds or changed. Cancel it and reject the record
        (``details.rejected_by: confirm_recheck``); nothing is released (the claim is not ours). A
        failed cancel leaves both for the next run."""
        row = workstore.load_pending(self.store.conn, pending_id)
        if row is None or row["status"] != "confirmed":
            return
        env = PendingEnv(
            self.store,
            self.svc.claims,
            self.svc.state_dir,
            self.svc.actor,
            tuple(self.svc.decision_ids),
            gateway=self.svc.gateway,
            restorer=self.svc.restorer,
        )
        try:
            reject_lost_claim(env, lease, row, item)
        except Failure as exc:
            self.report.error(str(item["id"]), _code(exc), "the held job could not be canceled")
            return
        self.report.canceled.append(str(item["id"]))

    def _retry(
        self, item: sqlite3.Row, lease: Lease, pending_id: str, job_id: str, attempt_no: int
    ) -> None:
        work_id = str(item["id"])
        ids = list(self.svc.decision_ids)
        audit = Attempt.begin(
            self.svc.state_dir,
            actor=self.svc.actor,
            decision_id=ids,
            target=work_id,
            action="pending_confirm",
            inputs={"work_id": work_id, "pending_id": pending_id},
        )
        args = ["retry", job_id, "--attempt", str(attempt_no), "--actor", self.svc.actor]
        args += [f"--decision-id={d}" for d in ids] + ["--json"]
        try:
            result = self.svc.gateway.call("jobsctl", args, attempt=audit, check=False)
        except LowerFailure as exc:
            _finish(audit, "unknown" if exc.transient else "failed")
            raise
        outcome = map_lower(result, CallContext(subject=Subject.STORED_JOB))
        if not outcome.ok:
            # a refusal (``attempt_mismatch``, ``not_terminal``, ``duplicate_key``) means the job is
            # not ours to retry; a transient failure may have been sent: either way the next sync
            # looks again
            _finish(audit, "unknown" if outcome.transient else "failed")
            self.report.error(work_id, "retry_failed", "the held job could not be retried")
            return
        data = result.data if isinstance(result.data, dict) else {}
        landed = data.get("changed") is False  # the attempt moved on: that retry already landed
        if landed:
            _finish(audit, "ok", changed=False)
        else:
            _finish(audit, "ok")
            self.report.retried.append(work_id)
        # the job was held at the recorded attempt when it was read, so an answer of
        # ``changed: false`` is the same end state as a retry of Repair: the escalation is over
        with self.store.transaction(lease) as conn:
            attention_store.clear_attention(conn, work_id, "job_held")


def _finish(attempt: Attempt, result: str, *, changed: bool | None = None) -> None:
    if changed is None:
        changed = None if result == "unknown" else result == "ok"
    try:
        attempt.finish(result, changed=changed)
    except StateError:
        pass  # a failed finish is a warning: the change stands


def _code(exc: BaseException) -> str:
    value = getattr(exc, "reason", None) or getattr(exc, "code", None)
    return value if isinstance(value, str) and value else "repair_failed"


__all__ = ["DEFERRAL_LIMIT", "Repair", "RepairReport"]
