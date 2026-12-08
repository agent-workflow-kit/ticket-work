"""``prune``: delete finished work items and their children (docs/interface.md, export, prune and
validate).

Bulk ``prune`` deletes finished work items (phase ``merged``, ``stopped`` or ``failed``) whose
``updated`` is older than ``retention.work`` (or ``--older-than``), and expired pending records
older than ``retention.pending``; ``prune --item KEY`` deletes one finished item regardless of age.

What is kept (counted in ``skipped`` for bulk; a refusal, exit 20 ``not_active``, for ``--item``):

- an item whose cleanup is not complete (``cleanup.teardown`` not ``done``/``not_needed`` or
  ``cleanup.claim`` not ``released``);
- an item that still has an attention reason or an open pending record (bulk and ``--item``: an
  open record would be orphaned; attention: bulk only, an explicit ``--item`` of a human is not
  held back by it);
- an item whose ticket lease is held by a live process (bulk).

The foreign keys have no cascade, so children (links, events, pending records) are deleted
explicitly before the ``work_items`` row, all in one transaction that verifies the ticket leases of
the deleted items. ``outbox`` rows and ``audit.jsonl`` are never touched; a ``prune`` log record is
written per deleted item after the commit (best effort, like every log record). ``--dry-run``
takes no lease, deletes nothing and writes nothing.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
from datetime import datetime, timedelta
from typing import Any

from . import durations
from .audit import append_log
from .leases import Lease, Leases
from .prompt import sweep_prompt_files
from .readside import CommandError, Output, parse_typed_key, resolve_one, usage
from .sanitize import sanitize_text
from .scope import FINISHED
from .statedir import StateError, state_dir_path
from .store import Store

_BOARD_RE = re.compile(r"[a-z][a-z0-9_-]{0,63}")  # board_name in schemas/defs.json
ITEM_LEASE_WAIT = 30.0
MAX_WARNINGS = 256
_COMPLETE_TEARDOWN = ("done", "not_needed")
_ITEM_SQL = (
    "SELECT id, board, phase, agent, cleanup_teardown, cleanup_claim, updated FROM work_items"
)


def _rows(conn: sqlite3.Connection, sql: str, *args: object) -> list[sqlite3.Row]:
    cursor = conn.execute(sql, args)
    cursor.row_factory = sqlite3.Row
    return cursor.fetchall()


def _cleanup_complete(row: sqlite3.Row) -> bool:
    return row["cleanup_teardown"] in _COMPLETE_TEARDOWN and row["cleanup_claim"] == "released"


def _blocker(conn: sqlite3.Connection, row: sqlite3.Row, *, attention: bool) -> str | None:
    """Why a finished item must be kept, or ``None``."""
    if not _cleanup_complete(row):
        return "cleanup"
    if conn.execute(
        "SELECT 1 FROM pending WHERE work_id = ? AND status = 'open' LIMIT 1", (row["id"],)
    ).fetchone():
        return "pending"
    if attention:
        stored = conn.execute(
            "SELECT attention FROM work_items WHERE id = ?", (row["id"],)
        ).fetchone()[0]
        if json.loads(stored):
            return "attention"
    return None


def _details(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "phase": row["phase"],
        "cleanup": {"teardown": row["cleanup_teardown"], "claim": row["cleanup_claim"]},
    }


def _agent_warning(row: sqlite3.Row) -> dict[str, Any] | None:
    """``agent_left`` for a deleted item whose stored agent is not torn down."""
    try:
        agent = json.loads(row["agent"]) if row["agent"] else None
    except ValueError:
        return None
    if not isinstance(agent, dict) or not isinstance(agent.get("id"), str) or not agent["id"]:
        return None
    if row["cleanup_teardown"] == "done" or agent.get("status") == "torn_down":
        return None
    return {
        "code": "agent_left",
        "message": sanitize_text(
            f"agent {agent['id']} of {row['id']} was not torn down", limit=1024
        ),
        "board": row["board"] if _BOARD_RE.fullmatch(str(row["board"])) else None,
        "tool": "agent-spawn",
    }


class _Plan:
    """What one prune does: the item rows, the skip count, the warnings and the counts."""

    def __init__(self) -> None:
        self.rows: list[sqlite3.Row] = []
        self.skipped = 0
        self.warnings: list[dict[str, Any]] = []
        self.removed = {"work_items": 0, "links": 0, "pending_resolved": 0, "pending_expired": 0}

    def result(self, *, dry_run: bool) -> dict[str, Any]:
        warnings = self.warnings
        if len(warnings) > MAX_WARNINGS:
            warnings = [
                *warnings[: MAX_WARNINGS - 1],
                {
                    "code": "warnings_truncated",
                    "message": f"{len(warnings) - MAX_WARNINGS + 1} more warnings not shown",
                    "board": None,
                    "tool": None,
                },
            ]
        return {
            "dry_run": dry_run,
            "removed": self.removed,
            "skipped": self.skipped,
            "warnings": warnings,
        }


def _apply(
    conn: sqlite3.Connection,
    ids: list[str],
    cutoff: str | None,
    pending_cutoff: str | None,
    plan: _Plan,
    *,
    delete: bool,
    attention: bool,
) -> None:
    """Count (and with ``delete``, delete) the items ``ids`` and the expired pending records. Each
    item is read again first: one that stopped being eligible since the selection (no longer
    finished, a blocker, or, with a ``cutoff``, no longer older than it) is skipped."""
    gone: set[str] = set()
    for work_id in ids:
        found = _rows(conn, f"{_ITEM_SQL} WHERE id = ?", work_id)
        if not found or found[0]["phase"] not in FINISHED:
            plan.skipped += 1
            continue
        row = found[0]
        if cutoff is not None and not (durations.is_ts(row["updated"]) and row["updated"] < cutoff):
            plan.skipped += 1
            continue
        if _blocker(conn, row, attention=attention) is not None:
            plan.skipped += 1
            continue
        count = _count_children(conn, work_id)
        for name, value in count.items():
            plan.removed[name] += value
        plan.removed["work_items"] += 1
        gone.add(work_id)
        plan.rows.append(row)
        warning = _agent_warning(row)
        if warning is not None:
            plan.warnings.append(warning)
        if delete:
            _delete_item(conn, work_id)
    if pending_cutoff is not None:
        stale = [
            (r["id"], r["work_id"])
            for r in _rows(
                conn,
                "SELECT id, work_id FROM pending WHERE status = 'expired' "
                "AND COALESCE(resolved, expires, created) < ? ORDER BY id",
                pending_cutoff,
            )
            # In a dry run the children of the planned items are still in the table; they are
            # already counted with their item.
            if r["work_id"] not in gone
        ]
        plan.removed["pending_expired"] += len(stale)
        if delete:
            for pending_id, _ in stale:
                conn.execute("DELETE FROM pending WHERE id = ?", (pending_id,))


def _count_children(conn: sqlite3.Connection, work_id: str) -> dict[str, int]:
    def one(sql: str) -> int:
        return int(conn.execute(sql, (work_id,)).fetchone()[0])

    return {
        "links": one("SELECT COUNT(*) FROM links WHERE work_id = ?"),
        "pending_resolved": one(
            "SELECT COUNT(*) FROM pending WHERE work_id = ? AND status IN ('confirmed', 'rejected')"
        ),
        "pending_expired": one(
            "SELECT COUNT(*) FROM pending WHERE work_id = ? AND status = 'expired'"
        ),
    }


def _delete_item(conn: sqlite3.Connection, work_id: str) -> None:
    """Children first (no cascade), then the item; the caller's transaction makes it atomic."""
    conn.execute("DELETE FROM links WHERE work_id = ?", (work_id,))
    conn.execute("DELETE FROM events WHERE work_id = ?", (work_id,))
    conn.execute("DELETE FROM pending WHERE work_id = ?", (work_id,))
    conn.execute("DELETE FROM work_items WHERE id = ?", (work_id,))


def _release(leases: list[Lease]) -> None:
    for lease in leases:
        try:
            lease.release()
        except StateError:
            pass  # the lease was taken over or the store failed; the delete result stands


def _bulk(
    store: Store, args: argparse.Namespace, plan: _Plan, cutoff: str | None, pending: str | None
) -> None:
    conn = store.conn
    selected: list[str] = []
    for row in _rows(
        conn,
        f"{_ITEM_SQL} WHERE phase IN ('merged', 'stopped', 'failed') ORDER BY updated, id",
    ):
        if not durations.is_ts(row["updated"]):
            plan.skipped += 1  # the age cannot be known: keep it
        elif cutoff is not None and row["updated"] < cutoff:
            selected.append(row["id"])
    leasing = Leases(store)
    if args.dry_run:
        # No lease is taken, but a live holder is counted as the real run counts it.
        free = []
        for work_id in selected:
            if _live_holder(leasing, work_id):
                plan.skipped += 1
            else:
                free.append(work_id)
        _apply(conn, free, cutoff, pending, plan, delete=False, attention=True)
        return
    leases: list[Lease] = []
    try:
        held: list[str] = []
        for work_id in selected:
            try:
                leases.append(leasing.acquire("ticket", work_id, timeout=0, timeout_reason="busy"))
                held.append(work_id)
            except StateError as exc:
                if exc.reason != "busy":
                    raise
                plan.skipped += 1
        with store.transaction(*leases) as tx:
            _apply(tx, held, cutoff, pending, plan, delete=True, attention=True)
    finally:
        _release(leases)


def _live_holder(leasing: Leases, work_id: str) -> bool:
    """Whether a live process holds the item's ticket lease (read only)."""
    info = leasing.info("ticket", work_id)
    return info is not None and info.alive


def _one(store: Store, args: argparse.Namespace, plan: _Plan) -> None:
    conn = store.conn
    work_id = resolve_one(conn, args.item)

    def check(connection: sqlite3.Connection) -> None:
        found = _rows(connection, f"{_ITEM_SQL} WHERE id = ?", work_id)
        if not found:
            raise CommandError(10, "not_found", "no such work item")
        row = found[0]
        if row["phase"] not in FINISHED:
            raise CommandError(
                20,
                "refused",
                "only a finished work item (merged, stopped or failed) can be pruned",
                reason="not_active",
                details=_details(row),
            )
        why = _blocker(connection, row, attention=False)
        if why is not None:
            if why == "pending":
                open_ids = ", ".join(
                    r["id"]
                    for r in _rows(
                        connection,
                        "SELECT id FROM pending WHERE work_id = ? AND status = 'open' "
                        "ORDER BY id LIMIT 5",
                        work_id,
                    )
                )
                message = sanitize_text(
                    f"an open pending record remains ({open_ids}); confirm or reject it first",
                    limit=1024,
                )
            else:
                message = "cleanup is not complete (teardown done or not_needed, claim released)"
            raise CommandError(20, "refused", message, reason="not_active", details=_details(row))

    if args.dry_run:
        if _live_holder(Leases(store), work_id):  # the real run waits for it, then reports busy
            raise StateError("busy", "the ticket lease is held by another process")
        check(conn)
        _apply(conn, [work_id], None, None, plan, delete=False, attention=False)
        return
    lease = Leases(store).acquire("ticket", work_id, timeout=ITEM_LEASE_WAIT, timeout_reason="busy")
    try:
        with store.transaction(lease) as tx:
            check(tx)
            _apply(tx, [work_id], None, None, plan, delete=True, attention=False)
    finally:
        _release([lease])


def _duration(text: str, name: str) -> timedelta:
    value = durations.parse_duration(text)
    if value is None:
        raise usage(f"{name} is not a duration such as 30d, 12h or 90m")
    return value


def _cutoff(moment: datetime, age: timedelta) -> str | None:
    """The timestamp ``age`` before ``moment``; ``None`` when nothing can be that old."""
    found = durations.back_from(moment, age)
    return None if found is None else durations.format_ts(found)


def prune_items(args: argparse.Namespace) -> Output:
    context = args.context
    data = context.config.data
    older = _duration(
        data["retention"]["work"] if args.older_than is None else args.older_than, "--older-than"
    )
    pending_age = _duration(data["retention"]["pending"], "retention.pending")
    moment = durations.now()
    cutoff = _cutoff(moment, older)
    if cutoff is None and args.older_than is not None:
        raise usage("--older-than is too long ago to be a date")
    # A retention too long for any date means nothing is old enough: keep everything.
    pending_cutoff = _cutoff(moment, pending_age)
    plan = _Plan()
    if args.item is not None:
        parse_typed_key(args.item)  # a value that is not a key is exit 2, also without a store
    store = context.open_store_if_exists()
    if store is None and args.item is not None:
        raise CommandError(10, "not_found", "no such work item")
    if store is not None:
        try:
            with store:
                if args.item is not None:
                    _one(store, args, plan)
                else:
                    _bulk(store, args, plan, cutoff, pending_cutoff)
        except sqlite3.Error as exc:  # the transaction was rolled back; nothing is half deleted
            raise StateError(
                "state_io", f"the state database failed: {type(exc).__name__}"
            ) from exc
    if not args.dry_run:
        _log_deleted(args, plan)
        if args.item is None:
            _sweep_prompts(plan, moment.timestamp())
    return _output(args, plan.result(dry_run=args.dry_run))


def _log_deleted(args: argparse.Namespace, plan: _Plan) -> None:
    state_dir = state_dir_path()
    for row in plan.rows:
        append_log(
            state_dir,
            {
                "event": "prune",
                "actor": args.context.actor,
                "decision_ids": list(args.decision_id or []),
                "work_id": row["id"],
                "outcome": "deleted",
            },
        )


def _sweep_prompts(plan: _Plan, now: float) -> None:
    try:
        sweep_prompt_files(state_dir_path(), now=now)
    except (StateError, OSError):
        plan.warnings.append(
            {
                "code": "prompt_sweep_failed",
                "message": "old prompt files could not be deleted",
                "board": None,
                "tool": None,
            }
        )


def _output(args: argparse.Namespace, result: dict[str, Any]) -> Output:
    if args.json:
        return Output(result)
    removed = result["removed"]
    verb = "would remove" if result["dry_run"] else "removed"
    summary = (
        f"{verb} {removed['work_items']} work items, {removed['links']} links, "
        f"{removed['pending_resolved']} resolved and {removed['pending_expired']} expired "
        f"pending records; skipped {result['skipped']}"
    )
    warnings = [sanitize_text(f"warning: {w['code']}: {w['message']}") for w in result["warnings"]]
    # --quiet suppresses the summary line only; a warning is never quiet.
    return Output(result, [] if args.quiet else [summary], warnings)
