"""Migration 2 adds the read side's columns to a version 1 database without touching its rows."""

from __future__ import annotations

from pathlib import Path

import pytest

from ticket_work import store as store_module
from ticket_work.store import MIGRATIONS, SCHEMA_VERSION, Store, is_additive


def columns(store: Store, table: str) -> set[str]:
    return {r[1] for r in store.conn.execute(f"PRAGMA table_info({table})")}


def test_version_1_database_upgrades_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "state"
    with monkeypatch.context() as old:
        old.setattr(store_module, "MIGRATIONS", MIGRATIONS[:1])
        old.setattr(store_module, "SCHEMA_VERSION", 1)
        with Store.open("t", state_dir=directory) as store:
            assert "state" not in columns(store, "links")
            store.conn.execute(
                "INSERT INTO work_items(id, site, key, phase, created, updated) "
                "VALUES ('s:K-1', 's', 'K-1', 'working', 'c', 'u')"
            )
            store.conn.execute(
                "INSERT INTO links(work_id, pr_id, created) VALUES ('s:K-1', 'p1', 'c')"
            )
    with Store.open("t", state_dir=directory) as store:
        assert store.schema_version == SCHEMA_VERSION >= 2
        assert {"state", "counts", "label_synced", "repo_display"} <= columns(store, "links")
        assert {"actor", "rule", "escalated_by"} <= columns(store, "pending")
        assert "rule" in columns(store, "events")
        row = store.conn.execute("SELECT state, counts, label_synced FROM links").fetchone()
        assert tuple(row) == ("linked", 1, 0)
        assert store.conn.execute("SELECT id FROM work_items").fetchone()[0] == "s:K-1"


def test_every_migration_statement_is_additive() -> None:
    assert all(is_additive(s) for migration in MIGRATIONS for s in migration)
