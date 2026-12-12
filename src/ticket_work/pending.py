"""Pending records: how one ends without being confirmed (``reject``, expiry), and the ``pending``
command (docs/interface.md, Pending confirmations).

``confirm`` is in ``pendingcmd``. What every ending of a pending start has in common is
``end_start``: the claim is released plainly (Claim release rules), the record becomes
``rejected`` or ``expired``, and the item ends in phase ``failed`` with ``restore_state: done``,
all in one transaction after the release (the release is idempotent, so a crash between the two
is repaired by running the same command again).

The expiry sweep of ``sync`` (#33, #36) calls ``expire_due``: it takes the ticket lease of each
item without waiting and skips an item whose lease is held. ``expire_record`` is the same for one
record under a lease the caller holds (``confirm`` and ``reject`` use it for an expired record).
A ``launch`` record (the job command's, #30) is ended by ``launchpending``: its expiry and
rejection cancel the job and restore the start when the agent never ran. An ``env`` built
without a gateway and a restorer leaves it open and reports it as skipped.
"""

from __future__ import annotations

import argparse
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import attention_store, durations, outbox, readside, workstore
from .audit import Attempt
from .claims import ClaimError, Claims, Outcome, decide, mark_released
from .gateway import Gateway
from .hook_payloads import WorkRef, build_payload
from .leases import Lease, Leases
from .sanitize import sanitize_text
from .startseams import Restorer
from .statedir import StateError
from .store import Store

CLOSE_ACTIONS = {"rejected": "pending_reject", "expired": "pending_expire"}
# the post-status outcome and reason of an ended pending start
STATUS_OUTCOMES = {"rejected": ("declined", "rejected"), "expired": ("failed", "expired")}


@dataclass(frozen=True)
class PendingEnv:
    """What ending a record needs: the store, the claim operations, the state directory and the
    actor and decision ids that sign the audit records."""

    store: Store
    claims: Claims | None
    state_dir: Path
    actor: str
    decision_ids: Sequence[str] = ()
    # what ending a ``launch`` record needs (cancel the job, restore the start): a caller that
    # leaves them out leaves such a record open
    gateway: Gateway | None = None
    restorer: Restorer | None = None


@dataclass
class ExpireReport:
    """What ``expire_due`` did: ``expired`` record ids, ``skipped`` (work id, why) for an item
    whose lease is held or a record this issue does not end (a ``launch`` record), and
    ``errors`` (pending id, error code)."""

    expired: list[str] = field(default_factory=lambda: [])
    skipped: list[tuple[str, str]] = field(default_factory=lambda: [])
    errors: list[tuple[str, str]] = field(default_factory=lambda: [])


def is_past(expires: str | None, created: str, now_ts: str) -> bool:
    """A record is past its expiry when its expiry is before now; one with no stored expiry (a
    writer never leaves that) reads its ``created`` time as the expiry."""
    return (expires or created) < now_ts


def end_start(
    env: PendingEnv,
    lease: Lease,
    row: sqlite3.Row,
    *,
    status: str,
    extra: dict[str, Any] | None = None,
    release: bool = True,
) -> bool:
    """End an open ``start`` record as ``rejected`` or ``expired``. Returns whether this call
    released the claim. ``release`` off (a claim that was lost, so is not ours) sends no release
    and only records that this store holds no claim.

    The claim is released plainly (a rejected or expired pending start; failure to release leaves
    ``cleanup.claim: held`` for the claim sweep, which releases the claim of a ``failed`` item).
    The item goes to phase ``failed`` with ``restore_state: done`` only when it is in phase
    ``pending``: any other phase is not this record's (a crash left a confirmed start applying),
    and only the record ends. Expiry also sets the attention ``pending_expired``."""
    conn = env.store.conn
    pending_id = str(row["id"])
    work_id = str(row["work_id"])
    item = workstore.load_item(conn, work_id)
    owns = item is not None and item["phase"] == "pending"
    attempt = Attempt.begin(
        env.state_dir,
        actor=env.actor,
        decision_id=list(env.decision_ids),
        target=work_id,
        action=CLOSE_ACTIONS[status],
        inputs={"work_id": work_id, "pending_id": pending_id},
    )
    released = False
    try:
        held = owns and item is not None and item["cleanup_claim"] == "held"
        if item is not None and held and release and env.claims:
            decision = decide(Outcome.HUMAN_BEFORE_APPLY)
            released = env.claims.release(
                item["site"], item["key"], decision.mode, work_id=work_id
            ).gone
        stamp = workstore.now_ts()
        with env.store.transaction(lease) as txn:
            details = {**workstore.pending_details(txn, pending_id), **(extra or {})}
            workstore.update_pending(
                txn, pending_id, status=status, resolved=stamp, details=details
            )
            if owns and item is not None:
                workstore.update_item(txn, work_id, phase="failed", restore_state="done", steps=[])
                if released or (held and not release):
                    mark_released(txn, work_id)
                if status == "expired":
                    attention_store.set_attention(
                        txn,
                        work_id,
                        "pending_expired",
                        None,
                        actor=env.actor,
                        now=stamp,
                        state_dir=env.state_dir,
                    )
                _enqueue_status(env, txn, item, row, status)
    except BaseException:
        try:
            attempt.finish("failed", changed=released)
        except StateError:
            pass
        raise
    try:
        attempt.finish("ok", changed=True)
    except StateError:
        pass  # the change stands; the pair stays open and reads as unknown
    return released


def _enqueue_status(
    env: PendingEnv, conn: sqlite3.Connection, item: sqlite3.Row, row: sqlite3.Row, status: str
) -> None:
    outcome, reason = STATUS_OUTCOMES[status]
    work_id = str(item["id"])
    ref = WorkRef(
        work_id=work_id,
        repo=str(item["repo"]),
        board=str(item["board"]),
        site=str(item["site"]),
        key=str(item["key"]),
        phase="failed",
        actor=env.actor,
        decision_ids=list(env.decision_ids),
    )
    payload = build_payload(
        "post-status",
        ref,
        event="started",
        rule="started",
        outcome=outcome,
        reason=reason,
        pending_id=str(row["id"]),
        pr_ids=[],
    )
    outbox.enqueue(conn, "post-status", payload, state_dir=env.state_dir)


def drop_record(
    env: PendingEnv, lease: Lease, row: sqlite3.Row, *, status: str, extra: dict[str, Any] | None
) -> None:
    """End a ``transition`` or ``comment`` record: the record only (expiry "drops the record only";
    a rejection fires no hook of its own: the event stays as ``sync`` recorded it)."""
    pending_id = str(row["id"])
    work_id = str(row["work_id"])
    attempt = Attempt.begin(
        env.state_dir,
        actor=env.actor,
        decision_id=list(env.decision_ids),
        target=work_id,
        action=CLOSE_ACTIONS[status],
        inputs={"work_id": work_id, "pending_id": pending_id},
    )
    try:
        with env.store.transaction(lease) as txn:
            details = {**workstore.pending_details(txn, pending_id), **(extra or {})}
            workstore.update_pending(
                txn, pending_id, status=status, resolved=workstore.now_ts(), details=details
            )
            _release_event(txn, row, status)
    except BaseException:
        try:
            attempt.finish("failed", changed=False)
        except StateError:
            pass
        raise
    try:
        attempt.finish("ok", changed=True)
    except StateError:
        pass


def reject_stopped_records(conn: sqlite3.Connection, work_id: str) -> list[str]:
    """A restart ends the stop its open ``stopped`` event records belonged to: each is rejected
    (``details.reason: restarted``) and its event marked ``declined``, in the caller's
    transaction. Returns the ids."""
    ended: list[str] = []
    stamp = workstore.now_ts()
    for pending_id in workstore.open_pending_ids(conn, work_id):
        row = workstore.load_pending(conn, pending_id)
        if (
            row is None
            or row["event"] != "stopped"
            or row["action"]
            not in (
                "transition",
                "comment",
            )
        ):
            continue
        workstore.update_pending(
            conn,
            pending_id,
            status="rejected",
            resolved=stamp,
            details={**workstore.pending_details(conn, pending_id), "reason": "restarted"},
        )
        _release_event(conn, row, "rejected")
        ended.append(pending_id)
    return ended


def supersede_earlier(
    conn: sqlite3.Connection, work_id: str, by_event: str, earlier: Iterable[str]
) -> list[str]:
    """A newer pull request event of the item was evaluated (applied or recorded pending): every
    open ``transition`` or ``comment`` record of an earlier pull request event is rejected
    (``details.superseded_by_event``) and its event marked ``declined``, in the caller's
    transaction (Pending confirmations). Returns the ids."""
    wanted = frozenset(earlier)
    ended: list[str] = []
    stamp = workstore.now_ts()
    for pending_id in workstore.open_pending_ids(conn, work_id):
        row = workstore.load_pending(conn, pending_id)
        if (
            row is None
            or row["event"] not in wanted
            or row["action"] not in ("transition", "comment")
        ):
            continue
        workstore.update_pending(
            conn,
            pending_id,
            status="rejected",
            resolved=stamp,
            details={
                **workstore.pending_details(conn, pending_id),
                "superseded_by_event": by_event,
            },
        )
        _release_event(conn, row, "rejected", reason="superseded")
        ended.append(pending_id)
    return ended


def _release_event(
    conn: sqlite3.Connection, row: sqlite3.Row, status: str, *, reason: str | None = None
) -> None:
    """The event of an ended ``transition`` or ``comment`` record (Events): a rejected record marks
    its event ``declined`` (reason ``superseded`` when a newer event ended the record, none for a
    refusal; only a superseded event still widens a later ``from`` chain); an expired one drops the
    event row so the next evaluation creates the record again (an event that is still ``pending``
    for this very record only)."""
    work_id, event, pending_id = str(row["work_id"]), row["event"], str(row["id"])
    if event is None:
        return
    if status == "rejected":
        conn.execute(
            "UPDATE events SET outcome = 'declined', reason = ? WHERE work_id = ? AND "
            "event = ? AND pending_id = ? AND outcome = 'pending'",
            (reason, work_id, event, pending_id),
        )
    elif status == "expired":
        phase = conn.execute("SELECT phase FROM work_items WHERE id = ?", (work_id,)).fetchone()
        if event == "pr_merged" and phase is not None and phase[0] == "merged":
            # a merged item is not covered by the Rules step any more except for the events that
            # still wait: the row stays as a reserved one, so the next sync creates the record again
            conn.execute(
                "UPDATE events SET outcome = NULL, reason = NULL, pending_id = NULL "
                "WHERE work_id = ? AND event = ? AND pending_id = ? AND outcome = 'pending'",
                (work_id, event, pending_id),
            )
        else:
            conn.execute(
                "DELETE FROM events WHERE work_id = ? AND event = ? AND pending_id = ? "
                "AND outcome = 'pending'",
                (work_id, event, pending_id),
            )


def expire_record(env: PendingEnv, lease: Lease, pending_id: str) -> str:
    """Expire one open record under the ticket lease the caller holds. Returns ``expired``,
    ``skipped_launch`` (a ``launch`` record: #30), ``not_open`` or ``not_due`` (the record changed
    since the caller looked: nothing is done)."""
    row = workstore.load_pending(env.store.conn, pending_id)
    if row is None or row["status"] != "open":
        return "not_open"
    if not is_past(row["expires"], row["created"], workstore.now_ts()):
        return "not_due"
    if row["action"] == "start":
        end_start(env, lease, row, status="expired")
    elif row["action"] in ("transition", "comment"):
        drop_record(env, lease, row, status="expired", extra=None)
    else:
        from . import launchpending  # a late import: launchpending needs this module's names

        if not launchpending.ready(env):
            return "skipped_launch"
        launchpending.end_launch(env, lease, row, status="expired")
    return "expired"


def expire_due(env: PendingEnv, leases: Leases, *, only: str | None = None) -> ExpireReport:
    """The expiry sweep (Sync order, Expiry): every open record past its expiry, one item at a
    time under its ticket lease, taken without waiting (a held lease skips the item; the next
    ``sync`` tries again). One failing record does not stop the others. ``only`` (``sync KEY``)
    restricts the sweep to the records of that work id."""
    report = ExpireReport()
    now_ts = workstore.now_ts()
    sql = "SELECT id, work_id FROM pending WHERE status = 'open' AND COALESCE(expires, created) < ?"
    args: tuple[str, ...] = (now_ts,)
    if only is not None:
        sql += " AND work_id = ?"
        args = (now_ts, only)
    due = env.store.conn.execute(sql + " ORDER BY work_id, created, id", args).fetchall()
    for pending_id, work_id in due:
        try:
            lease = leases.acquire("ticket", work_id, timeout=0.0)
        except StateError as exc:
            if exc.reason == "busy":
                report.skipped.append((work_id, "lease_held"))
            else:
                report.errors.append((pending_id, exc.reason))
            continue
        with lease:
            try:
                result = expire_record(env, lease, pending_id)
            except (
                StateError,
                attention_store.AttentionError,
                ClaimError,
                sqlite3.Error,
                OSError,
            ) as exc:
                report.errors.append((pending_id, str(getattr(exc, "reason", None) or "failed")))
                continue
        if result == "expired":
            report.expired.append(pending_id)
        elif result == "skipped_launch":
            report.skipped.append((work_id, "launch"))
    return report


# --- the pending command ------------------------------------------------------------------------


def render_pending(records: Sequence[dict[str, Any]]) -> list[str]:
    if not records:
        return ["no pending confirmations"]
    return [
        sanitize_text(
            f"{r['id']}  {r['status']}  {r['action']}  {r['target']}  expires {r['expires']}  "
            f"{r['summary']}"
        )
        for r in records
    ]


def list_pending(args: argparse.Namespace) -> readside.Output:
    """``pending [--all]``: the open records (a record past its expiry reads as ``expired`` and
    is not open); with ``--all`` also the confirmed, rejected and expired ones until pruned."""
    store = args.context.open_store_if_exists()
    records: list[dict[str, Any]] = []
    if store is not None:
        with store:
            now_ts = durations.format_ts(durations.now())
            cursor = store.conn.execute("SELECT * FROM pending ORDER BY created, id")
            cursor.row_factory = sqlite3.Row
            for row in cursor.fetchall():
                record = readside.pending_record(row, now_ts)
                if args.all or record["status"] == "open":
                    records.append(record)
    return readside.Output(
        {"items": records, "count": len(records)}, [] if args.json else render_pending(records)
    )
