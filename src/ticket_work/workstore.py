"""Writers of the work item, pending and event rows that the start order needs.

Every function takes the connection of a ``store.transaction(lease)`` the caller holds (a write
outside a transaction is refused), so the state change and its outbox event land together. The
readers of these rows are ``readside`` (``show``, ``list``); the pending writers here fill every
column the read side relies on (``actor``, ``rule``, ``escalated_by``, ``expires``).

Scope: only what ``start`` needs (#24). ``confirm``, ``reject`` and expiry (#26) and the sync
writers (#31, #32) add their own functions to this module.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any, Final

from . import durations
from .statedir import StateError

_B32: Final = "abcdefghijklmnopqrstuvwxyz234567"
JSON_COLUMNS: Final = frozenset(
    {
        "requested_keys",
        "claim",
        "previous",
        "intent",
        "steps",
        "job",
        "agent",
        "attention",
        "last_report",
        "last_artifact",
        "rejected_claims",
        "settings",
        "plan_sha256",
    }
)
_ITEM_COLUMNS: Final = frozenset(
    {
        "site",
        "key",
        "requested_keys",
        "board",
        "title",
        "phase",
        "repo",
        "branch",
        "base",
        "claim",
        "previous",
        "intent",
        "start_assignee",
        "started_status",
        "last_written_status",
        "run_started_at",
        "steps",
        "job",
        "agent",
        "attention",
        "cleanup_teardown",
        "cleanup_claim",
        "restore_state",
        "last_report",
        "last_artifact",
        "rejected_claims",
        "merge_wait",
        "settings",
        "run_token",
        "pending_answer",
        "store_id",
        "plan_sha256",
        "launch_sha256",
        "updated",
    }
)
_PENDING_COLUMNS: Final = frozenset(
    {
        "action",
        "event",
        "status",
        "plan_sha256",
        "launch_sha256",
        "summary",
        "details",
        "expires",
        "resolved",
        "actor",
        "rule",
        "escalated_by",
    }
)


def _require_transaction(conn: sqlite3.Connection) -> None:
    if not conn.in_transaction:
        raise StateError("no_transaction", "work item state is written inside a store transaction")


def now_ts() -> str:
    return durations.format_ts(durations.now())


def new_pending_id() -> str:
    """``pd-`` and 8 random characters of ``[a-z2-7]`` (``defs.json`` ``pending_id``)."""
    return "pd-" + "".join(secrets.choice(_B32) for _ in range(8))


def _encode(name: str, value: Any) -> Any:
    if name in JSON_COLUMNS and value is not None:
        return json.dumps(value, sort_keys=True, separators=(",", ":"))
    return value


def item_exists(conn: sqlite3.Connection, work_id: str) -> bool:
    return conn.execute("SELECT 1 FROM work_items WHERE id = ?", (work_id,)).fetchone() is not None


def load_item(conn: sqlite3.Connection, work_id: str) -> sqlite3.Row | None:
    cursor = conn.execute("SELECT * FROM work_items WHERE id = ?", (work_id,))
    cursor.row_factory = sqlite3.Row
    return cursor.fetchone()


def create_item(
    conn: sqlite3.Connection,
    work_id: str,
    *,
    site: str,
    key: str,
    store_id: str,
    now: str | None = None,
    **fields: Any,
) -> None:
    """Insert a new work item; ``fields`` are further columns (names are checked)."""
    _require_transaction(conn)
    stamp = now or now_ts()
    row: dict[str, Any] = {
        "id": work_id,
        "site": site,
        "key": key,
        "store_id": store_id,
        "phase": "applying",
        "created": stamp,
        "updated": stamp,
    }
    for name, value in fields.items():
        if name not in _ITEM_COLUMNS:
            raise ValueError(f"unknown work item column {name!r}")
        row[name] = value
    columns = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    conn.execute(
        f"INSERT INTO work_items({columns}) VALUES ({marks})",
        [_encode(name, value) for name, value in row.items()],
    )


def update_item(
    conn: sqlite3.Connection, work_id: str, *, now: str | None = None, **fields: Any
) -> None:
    """Set columns of an existing item (``updated`` moves to now unless given)."""
    _require_transaction(conn)
    values = dict(fields)
    values.setdefault("updated", now or now_ts())
    for name in values:
        if name not in _ITEM_COLUMNS:
            raise ValueError(f"unknown work item column {name!r}")
    assignments = ", ".join(f"{name} = ?" for name in values)
    cursor = conn.execute(
        f"UPDATE work_items SET {assignments} WHERE id = ?",
        [*(_encode(name, value) for name, value in values.items()), work_id],
    )
    if cursor.rowcount != 1:
        raise StateError("state_invalid", "the work item to update does not exist")


def clear_attention_reasons(conn: sqlite3.Connection, work_id: str, reasons: Sequence[str]) -> None:
    """Remove ``reasons`` from the stored attention list (a restart clears three of them).

    A removal fires no hook: only an addition does (Attention reasons)."""
    _require_transaction(conn)
    row = conn.execute("SELECT attention FROM work_items WHERE id = ?", (work_id,)).fetchone()
    if row is None:
        return
    try:
        entries = json.loads(row[0])
    except ValueError as exc:
        raise StateError("state_corrupt", "a stored attention list is not valid") from exc
    if not isinstance(entries, list):
        raise StateError("state_corrupt", "a stored attention list is not valid")
    kept: list[Any] = [
        e
        for e in entries
        if not (isinstance(e, dict) and e.get("reason") in reasons)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    ]
    if len(kept) != len(entries):  # pyright: ignore[reportUnknownArgumentType]
        conn.execute(
            "UPDATE work_items SET attention = ? WHERE id = ?",
            (json.dumps(kept, sort_keys=True, separators=(",", ":")), work_id),
        )


# --- pending records ----------------------------------------------------------------------------


def insert_pending(
    conn: sqlite3.Connection,
    work_id: str,
    *,
    action: str,
    actor: str,
    summary: str,
    expires_in: timedelta,
    plan_sha256: Mapping[str, str],
    launch_sha256: str | None,
    details: Mapping[str, Any],
    event: str | None = None,
    rule: str | None = None,
    escalated_by: str | None = None,
    now: datetime | None = None,
) -> str:
    """Insert an open pending record and return its id. ``expires`` is always set (the read side
    treats a missing one as already expired)."""
    _require_transaction(conn)
    moment = now or durations.now()
    created = durations.format_ts(moment)
    expires = durations.format_ts(moment + expires_in)
    pending_id = new_pending_id()
    conn.execute(
        "INSERT INTO pending(id, work_id, action, event, status, plan_sha256, launch_sha256, "
        "summary, details, created, expires, actor, rule, escalated_by) "
        "VALUES (?, ?, ?, ?, 'open', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            pending_id,
            work_id,
            action,
            event,
            json.dumps(dict(plan_sha256), sort_keys=True, separators=(",", ":")),
            launch_sha256,
            summary,
            json.dumps(dict(details), sort_keys=True, separators=(",", ":")),
            created,
            expires,
            actor,
            rule,
            escalated_by,
        ),
    )
    return pending_id


def update_pending(conn: sqlite3.Connection, pending_id: str, **fields: Any) -> None:
    _require_transaction(conn)
    for name in fields:
        if name not in _PENDING_COLUMNS:
            raise ValueError(f"unknown pending column {name!r}")
    values = {
        name: (
            json.dumps(v, sort_keys=True, separators=(",", ":"))
            if name in ("details", "plan_sha256") and v is not None
            else v
        )
        for name, v in fields.items()
    }
    assignments = ", ".join(f"{name} = ?" for name in values)
    conn.execute(f"UPDATE pending SET {assignments} WHERE id = ?", [*values.values(), pending_id])


def load_pending(conn: sqlite3.Connection, pending_id: str) -> sqlite3.Row | None:
    cursor = conn.execute("SELECT * FROM pending WHERE id = ?", (pending_id,))
    cursor.row_factory = sqlite3.Row
    return cursor.fetchone()


def open_pending_ids(
    conn: sqlite3.Connection, work_id: str, action: str | None = None
) -> list[str]:
    sql = "SELECT id FROM pending WHERE work_id = ? AND status = 'open'"
    args: list[Any] = [work_id]
    if action is not None:
        sql += " AND action = ?"
        args.append(action)
    return [r[0] for r in conn.execute(sql + " ORDER BY created, id", args)]


def pending_details(conn: sqlite3.Connection, pending_id: str) -> dict[str, Any]:
    row = conn.execute("SELECT details FROM pending WHERE id = ?", (pending_id,)).fetchone()
    if row is None:
        return {}
    loaded = json.loads(row[0])
    return loaded if isinstance(loaded, dict) else {}  # pyright: ignore[reportUnknownVariableType]


def count_open_pending(conn: sqlite3.Connection, action: str) -> int:
    return int(
        conn.execute(
            "SELECT COUNT(*) FROM pending WHERE action = ? AND status = 'open'", (action,)
        ).fetchone()[0]
    )


# --- events -------------------------------------------------------------------------------------


def record_event(
    conn: sqlite3.Connection,
    work_id: str,
    event: str,
    event_key: str,
    *,
    outcome: str,
    reason: str | None = None,
    rule: str | None = None,
    pending_id: str | None = None,
    now: str | None = None,
) -> bool:
    """Record an applied event once per ``(work id, event, key)``; False when it was recorded."""
    _require_transaction(conn)
    cursor = conn.execute(
        "INSERT OR IGNORE INTO events(work_id, event, event_key, outcome, reason, rule, "
        "pending_id, ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (work_id, event, event_key, outcome, reason, rule, pending_id, now or now_ts()),
    )
    return cursor.rowcount == 1


def load_event(
    conn: sqlite3.Connection, work_id: str, event: str, event_key: str
) -> sqlite3.Row | None:
    cursor = conn.execute(
        "SELECT * FROM events WHERE work_id = ? AND event = ? AND event_key = ?",
        (work_id, event, event_key),
    )
    cursor.row_factory = sqlite3.Row
    return cursor.fetchone()


def set_event(
    conn: sqlite3.Connection,
    work_id: str,
    event: str,
    event_key: str,
    *,
    outcome: str,
    reason: str | None = None,
    rule: str | None = None,
    rule_hash: str | None = None,
    seen_status: str | None = None,
    pending_id: str | None = None,
    now: str | None = None,
) -> None:
    """Record the outcome of an event, or replace the outcome of an earlier evaluation of it (a
    retry-on-change outcome, or an open ``pending`` that was confirmed or rejected)."""
    _require_transaction(conn)
    conn.execute(
        "INSERT INTO events(work_id, event, event_key, outcome, reason, rule, rule_hash, "
        "seen_status, pending_id, ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(work_id, event, event_key) DO UPDATE SET outcome = excluded.outcome, "
        "reason = excluded.reason, rule = excluded.rule, rule_hash = excluded.rule_hash, "
        "seen_status = excluded.seen_status, pending_id = excluded.pending_id, ts = excluded.ts",
        (
            work_id,
            event,
            event_key,
            outcome,
            reason,
            rule,
            rule_hash,
            seen_status,
            pending_id,
            now or now_ts(),
        ),
    )


def consume_confirmed_launches(conn: sqlite3.Connection, work_id: str, closed_by: str) -> list[str]:
    """Consume every ``confirmed`` ``launch`` record of the item that is not consumed yet (the
    caller holds the ticket lease and a transaction): ``stop`` and a restart end the run those
    records approved, so none may approve a later one (the skip of ``pre-launch`` is bound to the
    job id only, and the stored attempt is not compared). Returns the ids."""
    consumed: list[str] = []
    rows = conn.execute(
        "SELECT id FROM pending WHERE work_id = ? AND action = 'launch' AND status = 'confirmed' "
        "AND COALESCE(json_extract(details, '$.consumed'), 0) = 0 ORDER BY created, id",
        (work_id,),
    ).fetchall()
    for (pending_id,) in rows:
        update_pending(
            conn,
            pending_id,
            details={
                **pending_details(conn, pending_id),
                "consumed": True,
                "closed_by": closed_by,
            },
        )
        consumed.append(pending_id)
    return consumed


def reserve_event(conn: sqlite3.Connection, work_id: str, event: str, event_key: str) -> None:
    """Reserve an event whose evaluation follows in the same command (a row with no outcome), in
    the transaction of the state change that makes it due: a crash in between leaves a reserved
    row, which the command finds when it is run again. An event that has a row keeps it."""
    _require_transaction(conn)
    conn.execute(
        "INSERT OR IGNORE INTO events(work_id, event, event_key, outcome, ts) "
        "VALUES (?, ?, ?, NULL, ?)",
        (work_id, event, event_key, now_ts()),
    )


def reserved_event(conn: sqlite3.Connection, work_id: str, event: str, event_key: str) -> bool:
    """Whether the event has a reserved row that no evaluation has ended yet."""
    row = load_event(conn, work_id, event, event_key)
    return row is not None and row["outcome"] is None
