"""Rule B-2 of the browse TUI: a session writes nothing (docs/design/browse-tui.md, B-2). A Pilot
session presses every key against a populated state directory, with the real read path, and the
state directory must hold no new file but the SQLite ``-wal`` and ``-shm`` side files, equal table
dumps, and equal audit, log and configuration bytes. A store that needs a migration is the one
case where the read path writes, and only the migration. Needs the extra (run in CI)."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tests.helpers import require_textual
from tests.storefix import INSTANCE, add_event, open_store, setup_environment, state_path
from tests.test_readside import seed_mixed

require_textual()

from textual import events  # noqa: E402

from ticket_work import store as store_module  # noqa: E402
from ticket_work.browse import app as browse_app  # noqa: E402
from ticket_work.browse import keys, source  # noqa: E402
from ticket_work.browse.interrupt import Interrupt  # noqa: E402
from ticket_work.store import MIGRATIONS, SCHEMA_VERSION, Store  # noqa: E402

SIDE_FILES = {"state.db-wal", "state.db-shm"}
QUIT_KEYS = {"q", "ctrl+q", "ctrl+c"}


class Context:
    """The context ``browse`` has: the store opened as ``list`` opens it (nothing created)."""

    def open_store_if_exists(self) -> Store | None:
        if not (state_path() / "state.db").exists():
            return None
        return Store.open(INSTANCE, create=False)


@pytest.fixture(autouse=True)
def environment(monkeypatch: pytest.MonkeyPatch) -> None:
    setup_environment(monkeypatch)


def files_of(root: Path) -> dict[str, bytes | None]:
    """Every file under ``root`` (the contents of the ones that are not the database)."""
    out: dict[str, bytes | None] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            relative = str(path.relative_to(root))
            out[relative] = None if relative.startswith("state.db") else path.read_bytes()
    return out


def dump(db: Path) -> dict[str, tuple[list[str], list[tuple[Any, ...]]]]:
    conn = sqlite3.connect(db)
    try:
        tables = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
            )
        ]
        out: dict[str, tuple[list[str], list[tuple[Any, ...]]]] = {}
        for table in tables:
            cursor = conn.execute(f'SELECT * FROM "{table}" ORDER BY rowid')  # noqa: S608
            columns = [d[0] for d in cursor.description]
            out[table] = (columns, [tuple(r) for r in cursor.fetchall()])
        return out
    finally:
        conn.close()


def populate(tmp_path: Path) -> tuple[Path, Path]:
    """A populated store plus audit, log and configuration files: (state dir, config dir)."""
    seed_mixed()
    with open_store() as store:
        for n in range(5):
            add_event(store, "s:K-2", "pr_opened", f"k{n}", f"2026-12-07T10:0{n}:00Z")
    directory = state_path()
    (directory / "audit.jsonl").write_bytes(b'{"seq":1,"ts":"2026-12-07T10:00:00Z"}\n')
    (directory / "log.jsonl").write_bytes(b'{"ts":"2026-12-07T10:00:00Z"}\n')
    for path in (directory / "audit.jsonl", directory / "log.jsonl"):
        path.chmod(0o600)
    config = tmp_path / "xdg-config" / "ticket-work"
    config.mkdir(parents=True)
    (config / "config.yaml").write_text("instance: t\n", encoding="utf-8")
    return directory, tmp_path / "xdg-config"


def every_key() -> list[str]:
    names = [n for b in keys.BINDINGS for n in b.names if n not in QUIT_KEYS]
    return [*names, *"0123456789", "x", "tab", "ctrl+x", "f1", "delete", "backspace"]


def session(timeout: float = 120) -> browse_app.BrowseApp:
    """Press every key against the real read path, then a refresh, then quit."""
    context = Context()
    app = browse_app.BrowseApp(
        Interrupt(),
        snapshot=source.read_snapshot(context, None),
        reader=lambda: source.read_snapshot(context, None),
        detail_reader=lambda work_id: source.read_detail(context, work_id),
    )

    async def settle(pilot: Any) -> None:
        deadline = time.monotonic() + timeout
        while app.reads.busy("rows") or app.reads.busy("detail"):
            assert time.monotonic() < deadline
            app.tick()
            await pilot.pause()
            await asyncio.sleep(0)
        app.tick()

    async def scenario() -> None:
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            for _round in range(2):  # the second round runs with the pane in another state
                for key in every_key():
                    await pilot.press(key)
                    await settle(pilot)
                    if app.model.panel is not None or app.model.filter_line is not None:
                        await pilot.press("escape")  # leave the panel or the filter line open
                        await settle(pilot)
            # the panel keys by hand: apply a query, lift and restore the retention rule, filter,
            # a preset, a history walk, a paste, then clear everything
            await pilot.press("F", "1", "tab", "1", "tab", "enter")  # preset on, off, apply ""
            await settle(pilot)
            await pilot.press("F", *"pending > 0 AND", "enter")  # an error: nothing is applied
            await pilot.press("ctrl+u", "up", "escape")
            await pilot.press("F", *"needs_attention", "enter")
            await settle(pilot)
            await pilot.press("a")
            await settle(pilot)
            await pilot.press("a")
            await settle(pilot)
            app.post_message(events.Paste("title\x1b[2J = 'x'\n"))
            await pilot.press("/", *"K-", "enter")
            await settle(pilot)
            await pilot.press("escape", "F", "ctrl+u", "enter")  # clear the filter, then the query
            await settle(pilot)
            await pilot.press("enter")  # open the pane on the current item, read the detail
            await settle(pilot)
            await pilot.press("r")
            await settle(pilot)
            await pilot.press("q")

    asyncio.run(asyncio.wait_for(scenario(), timeout=300))
    return app


def test_b2_read_only_session(tmp_path: Path) -> None:
    directory, config = populate(tmp_path)
    before_state, before_config = files_of(directory), files_of(config)
    before_dump = dump(directory / "state.db")
    app = session()
    assert app.return_code == 0 and app.reads.alive == 0
    after_state = files_of(directory)
    new = set(after_state) - set(before_state)
    assert new <= SIDE_FILES, new  # no new file but the WAL and the shared-memory file
    assert set(before_state) <= set(after_state)
    for name in ("audit.jsonl", "log.jsonl"):
        assert after_state[name] == before_state[name]  # the same bytes
    assert files_of(config) == before_config
    assert dump(directory / "state.db") == before_dump  # every table, row for row


def test_b2_the_session_really_read_the_store(tmp_path: Path) -> None:
    """Guards the guard: the session above reads rows and details (it would pass trivially on an
    app that read nothing)."""
    populate(tmp_path)
    app = session()
    assert app.model.rows and app.model.read_at is not None
    assert app.reads.alive == 0


def test_b2_migration_case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A store at an older schema is migrated by the first read, as ``list`` migrates it; that is
    the only write of the session."""
    with monkeypatch.context() as old:
        old.setattr(store_module, "MIGRATIONS", MIGRATIONS[:1])
        old.setattr(store_module, "SCHEMA_VERSION", 1)
        with open_store() as store:
            store.conn.execute(
                "INSERT INTO work_items(id, site, key, phase, created, updated) "
                "VALUES ('s:K-1', 's', 'K-1', 'working', '2026-12-07T10:00:00Z', "
                "'2026-12-07T10:00:00Z')"
            )
            store.conn.execute(
                "INSERT INTO links(work_id, pr_id, created) VALUES ('s:K-1', 'p1', 'c')"
            )
    directory = state_path()
    (directory / "audit.jsonl").write_bytes(b'{"seq":1}\n')
    (directory / "audit.jsonl").chmod(0o600)
    before_state = files_of(directory)
    before_dump = dump(directory / "state.db")
    assert SCHEMA_VERSION > 1

    session_app: Callable[[], browse_app.BrowseApp] = session
    app = session_app()
    assert app.return_code == 0 and app.reads.alive == 0

    after_state = files_of(directory)
    assert set(after_state) - set(before_state) <= SIDE_FILES
    assert after_state["audit.jsonl"] == before_state["audit.jsonl"]
    after_dump = dump(directory / "state.db")
    assert set(before_dump) <= set(after_dump)
    for table, (columns, rows_before) in before_dump.items():
        after_columns, rows_after = after_dump[table]
        picked = [after_columns.index(c) for c in columns]
        projected = [tuple(r[i] for i in picked) for r in rows_after]
        if table == "meta":
            assert [r for r in projected if r[0] != "schema_version"] == [
                r for r in rows_before if r[0] != "schema_version"
            ]
        else:
            assert projected == rows_before, table  # the migration only added columns
    meta = dict(after_dump["meta"][1])
    assert meta["schema_version"] == str(SCHEMA_VERSION)  # the migration did happen
    assert [r for r in app.model.rows][0]["id"] == "s:K-1"

    # a later refresh read (the list and one detail) finds the store migrated and writes nothing
    context = Context()
    source.read_snapshot(context, None)
    assert source.read_detail(context, "s:K-1") is not None
    assert files_of(directory) == after_state
    assert dump(directory / "state.db") == after_dump
