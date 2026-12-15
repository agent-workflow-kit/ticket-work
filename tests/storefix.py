"""Seeding helpers for the read-side tests: rows written straight into ``state.db`` (the writers
of these tables belong to later issues), a fixed clock and a runner that returns the exit code and
the parsed output."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from ticket_work import durations
from ticket_work.cli import main
from ticket_work.statedir import state_dir_path
from ticket_work.store import Store

INSTANCE = "t"
NOW = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
FAR_EXPIRY = timedelta(days=3650)  # a record a child process reads outlives the real clock
RECENT = "2026-12-07T10:00:00Z"
OLD = "2026-06-01T00:00:00Z"  # more than 90 days before NOW


def setup_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fixed instance and clock every read-side test uses."""
    monkeypatch.setenv("TICKET_WORK_INSTANCE", INSTANCE)
    monkeypatch.setattr(durations, "now", lambda: NOW)


def open_store() -> Store:
    return Store.open(INSTANCE)


def add_item(store: Store, work_id: str = "s:K-1", **fields: Any) -> str:
    site, _, key = work_id.partition(":")
    row: dict[str, Any] = {
        "id": work_id,
        "site": site,
        "key": key,
        "requested_keys": "[]",
        "board": "main",
        "title": "A title",
        "phase": "working",
        "repo": "host/o/r",
        "branch": f"feat/{key.lower()}",
        "base": "main",
        "steps": "[]",
        "attention": "[]",
        "cleanup_teardown": "not_needed",
        "cleanup_claim": "held",
        "restore_state": "none",
        "rejected_claims": "[]",
        "store_id": "q" * 26,
        "created": RECENT,
        "updated": RECENT,
    }
    row.update(fields)
    columns = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    store.conn.execute(f"INSERT INTO work_items({columns}) VALUES ({marks})", list(row.values()))
    return work_id


def add_finished(store: Store, work_id: str, phase: str = "merged", **fields: Any) -> str:
    """A finished item with complete cleanup, last updated long ago."""
    base: dict[str, Any] = {
        "phase": phase,
        "cleanup_teardown": "done",
        "cleanup_claim": "released",
        "updated": OLD,
    }
    base.update(fields)
    return add_item(store, work_id, **base)


def add_link(store: Store, work_id: str, pr_id: str = "p1", **fields: Any) -> None:
    row: dict[str, Any] = {
        "work_id": work_id,
        "pr_id": pr_id,
        "repo_id": "host/o/r",
        "url": f"https://host/o/r/pull/{pr_id.lstrip('p')}",
        "tier": "claimed",
        "created": RECENT,
    }
    row.update(fields)
    columns = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    store.conn.execute(f"INSERT INTO links({columns}) VALUES ({marks})", list(row.values()))


def add_pending(store: Store, work_id: str, pending_id: str = "pd-aaaaaaaa", **fields: Any) -> None:
    row: dict[str, Any] = {
        "id": pending_id,
        "work_id": work_id,
        "action": "transition",
        "status": "open",
        "plan_sha256": json.dumps({"transition": "a" * 64}),
        "summary": "move to review",
        "created": RECENT,
        "expires": durations.format_ts(NOW + FAR_EXPIRY),  # a child reads it with the real clock
        "actor": "auto:cron",
        "event": "pr_opened",
        "rule": "pr_opened",
    }
    row.update(fields)
    columns = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    store.conn.execute(f"INSERT INTO pending({columns}) VALUES ({marks})", list(row.values()))


def add_event(store: Store, work_id: str, event: str, key: str, ts: str, **fields: Any) -> None:
    row: dict[str, Any] = {
        "work_id": work_id,
        "event": event,
        "event_key": key,
        "outcome": "applied",
        "ts": ts,
    }
    row.update(fields)
    columns = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    store.conn.execute(f"INSERT INTO events({columns}) VALUES ({marks})", list(row.values()))


def count(store: Store, table: str) -> int:
    return int(store.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def state_path() -> Any:
    return state_dir_path()


def run(
    capsys: pytest.CaptureFixture[str], *argv: str, json_mode: bool = True
) -> tuple[int, Any, str]:
    """Run the CLI in process; return the exit code, the parsed stdout (JSON, or the raw text
    in text mode) and stderr."""
    code = main([*(["--json"] if json_mode else []), *argv])
    captured = capsys.readouterr()
    out: Any = captured.out
    if json_mode and out.strip():
        out = json.loads(out)
    return code, out, captured.err
