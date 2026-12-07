"""The outbox: post hooks delivered at least once (docs/interface.md, Hooks).

``enqueue`` writes one row inside the caller's store transaction, so an event exists exactly when
the state change that caused it was committed. ``deliver`` runs the pending rows after the command
printed its result (and at later syncs): the row's attempt counter is raised and committed before
the hooks run, so a crash during a delivery leaves the row pending and counted, the next delivery
sends the same payload with the same ``event_id`` again, and a hook that keeps crashing the tool
ends dead after ``MAX_ATTEMPTS`` runs (a pending row found with that many attempts is marked dead
without a run). A delivered row is deleted. Two overlapping deliveries may both run one row's
hooks, and each claim counts as an attempt: delivery is at least once and consumers dedupe on
``event_id``.

Growth is bounded: at most ``MAX_PENDING`` pending rows (the oldest becomes dead when a new event
would pass it) and ``MAX_DEAD`` dead rows (the oldest are deleted); one delivery looks at most at
``BATCH`` rows and stops starting rows after ``budget_s`` seconds.

The ``audit`` column of the table is for audit pairs that could not be written; it is unused here.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .hooks import POST_HOOKS, HookError, Hooks, log_event_dropped, validate_payload
from .store import Store, StoreLease

# docs/interface.md, Hooks: retried at most 5 times after the first run, then dead.
MAX_ATTEMPTS = 6
MAX_PENDING = 1000
MAX_DEAD = 200
BATCH = 25
DEFAULT_BUDGET_SECONDS = 300.0
_B32 = "abcdefghijklmnopqrstuvwxyz234567"


def new_event_id() -> str:
    """A fresh ``event_id`` (``defs.json#/$defs/event_id``): ``ev-`` and 26 random characters."""
    return "ev-" + "".join(secrets.choice(_B32) for _ in range(26))


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def enqueue(
    conn: sqlite3.Connection,
    hook: str,
    payload: Mapping[str, Any],
    *,
    state_dir: Path | None = None,
) -> str:
    """Add a post hook event and return its ``event_id``. ``payload`` is the hook payload without
    ``event_id``; it is validated with the id added. Must run inside ``store.transaction(...)``,
    in the transaction of the state change that the event reports.

    When the pending bound pushes older rows to dead, each one is logged at ``error`` if
    ``state_dir`` is given; without it the eviction is silent."""
    if hook not in POST_HOOKS:
        raise HookError(f"{hook!r} is not a post hook")
    if not conn.in_transaction:
        raise HookError("an outbox event is written inside the transaction of its state change")
    event_id = new_event_id()
    full = {**payload, "event_id": event_id}
    validate_payload(hook, full)
    pending = int(
        conn.execute("SELECT COUNT(*) FROM outbox WHERE status = 'pending'").fetchone()[0]
    )
    if pending >= MAX_PENDING:
        evicted = conn.execute(
            "SELECT seq, event_id, hook, payload FROM outbox WHERE status = 'pending' "
            "ORDER BY seq LIMIT ?",
            (pending - MAX_PENDING + 1,),
        ).fetchall()
        conn.executemany(
            "UPDATE outbox SET status = 'dead' WHERE seq = ?", [(r[0],) for r in evicted]
        )
        for _, old_id, old_hook, old_raw in evicted:
            log_event_dropped(state_dir, old_hook, old_raw, old_id)
    conn.execute(
        "INSERT INTO outbox(event_id, hook, payload, status, attempts, created) "
        "VALUES (?, ?, ?, 'pending', 0, ?)",
        (event_id, hook, json.dumps(full, ensure_ascii=True, separators=(",", ":")), _now()),
    )
    _trim_dead(conn)
    return event_id


def _trim_dead(conn: sqlite3.Connection) -> None:
    conn.execute(
        "DELETE FROM outbox WHERE status = 'dead' AND seq NOT IN "
        "(SELECT seq FROM outbox WHERE status = 'dead' ORDER BY seq DESC LIMIT ?)",
        (MAX_DEAD,),
    )


def counts(conn: sqlite3.Connection) -> dict[str, int]:
    """Rows by status (``pending``, ``dead``)."""
    rows = conn.execute("SELECT status, COUNT(*) FROM outbox GROUP BY status").fetchall()
    return {str(status): int(n) for status, n in rows}


@dataclass(frozen=True)
class DeliveryReport:
    """``delivered`` rows done, ``failed`` rows left pending for a later retry, ``dead`` rows that
    ran out of attempts, ``deferred`` rows not started (batch or budget)."""

    delivered: int = 0
    failed: int = 0
    dead: int = 0
    deferred: int = 0


def deliver(
    store: Store,
    hooks: Hooks,
    *leases: StoreLease,
    limit: int = BATCH,
    budget_s: float = DEFAULT_BUDGET_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> DeliveryReport:
    """Deliver pending rows in order, oldest first. ``leases`` are the leases the caller holds
    (every store write goes through ``store.transaction(*leases)``). A failing row never stops the
    later ones; nothing here raises for a hook's own failure."""
    total = int(
        store.conn.execute("SELECT COUNT(*) FROM outbox WHERE status = 'pending'").fetchone()[0]
    )
    rows = store.conn.execute(
        "SELECT seq, hook, payload, attempts, event_id FROM outbox WHERE status = 'pending' "
        "ORDER BY seq LIMIT ?",
        (limit,),
    ).fetchall()
    started = clock()
    delivered = failed = dead = begun = 0
    for seq, hook, raw, attempts, event_id in rows:
        if clock() - started >= budget_s:
            break
        begun += 1
        if attempts >= MAX_ATTEMPTS:
            # Counted but never finished (a run that kills the tool every time): dead, not run.
            with store.transaction(*leases) as conn:
                dead_now = conn.execute(
                    "UPDATE outbox SET status = 'dead' WHERE seq = ? AND status = 'pending' "
                    "AND attempts >= ?",
                    (seq, MAX_ATTEMPTS),
                ).rowcount
                _trim_dead(conn)
            if dead_now == 1:
                dead += 1
                log_event_dropped(hooks.state_dir, hook, raw, event_id)
            continue
        # Write ahead: the attempt is counted before the hooks run.
        with store.transaction(*leases) as conn:
            claimed = conn.execute(
                "UPDATE outbox SET attempts = attempts + 1 "
                "WHERE seq = ? AND status = 'pending' AND attempts = ?",
                (seq, attempts),
            ).rowcount
        if claimed != 1:
            # Another delivery counted an attempt on this row after we read it; its hooks may
            # also run, so a row can be delivered twice (at least once; consumers dedupe).
            continue
        attempt = attempts + 1
        ok = _run_row(hooks, hook, raw, final=attempt >= MAX_ATTEMPTS)
        with store.transaction(*leases) as conn:
            if ok:
                conn.execute("DELETE FROM outbox WHERE seq = ?", (seq,))
            elif attempt >= MAX_ATTEMPTS:
                conn.execute("UPDATE outbox SET status = 'dead' WHERE seq = ?", (seq,))
                _trim_dead(conn)
            if ok:
                delivered += 1
            elif attempt >= MAX_ATTEMPTS:
                dead += 1
            else:
                failed += 1
    return DeliveryReport(delivered, failed, dead, total - begun)


def _run_row(hooks: Hooks, hook: str, raw: str, *, final: bool) -> bool:
    """Run one row's hooks; ``False`` for a failure or a row that can no longer be sent (a
    payload that does not validate any more is never sent: it fails until it is dead)."""
    try:
        payload: Any = json.loads(raw)
        if not isinstance(payload, dict):
            return False
        return hooks.run_post(hook, payload, final=final).ok  # pyright: ignore[reportUnknownArgumentType]
    except (ValueError, HookError):
        return False
