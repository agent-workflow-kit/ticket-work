"""The state store: creation, modes, additive migrations, schema_newer, the instance check."""

from __future__ import annotations

import os
import re
import sqlite3
import stat
from pathlib import Path

import pytest

from ticket_work import store as store_module
from ticket_work.statedir import StateError, state_dir_path
from ticket_work.store import MIGRATIONS, SCHEMA_VERSION, Store, is_additive

TABLES = {"meta", "work_items", "links", "pending", "events", "outbox", "leases"}
STORE_ID_RE = re.compile(r"^[a-z2-7]{26}$")


def mode(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


def tables(path: Path) -> set[str]:
    with sqlite3.connect(path) as conn:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return {r[0] for r in rows if not r[0].startswith("sqlite_")}


def test_first_open_creates_every_table_and_a_store_id(tmp_path: Path) -> None:
    state = tmp_path / "state"
    with Store.open("host-a", state_dir=state) as store:
        assert STORE_ID_RE.match(store.store_id)
        assert store.holder == f"ticket-work:host-a:{store.store_id}"
        assert store.schema_version == SCHEMA_VERSION
        assert store.meta("instance") == "host-a"
    assert TABLES <= tables(state / "state.db")


def test_default_state_dir_is_the_xdg_state_home(tmp_path: Path) -> None:
    with Store.open("host-a") as store:
        assert store.path == state_dir_path() / "state.db"
    assert (state_dir_path() / "state.db").is_file()


def test_store_id_is_stable_across_opens_and_random_across_stores(tmp_path: Path) -> None:
    with Store.open("h", state_dir=tmp_path / "a") as first:
        first_id = first.store_id
    with Store.open("h", state_dir=tmp_path / "a") as again:
        assert again.store_id == first_id
    with Store.open("h", state_dir=tmp_path / "b") as other:
        assert other.store_id != first_id


def test_database_is_in_wal_mode(tmp_path: Path) -> None:
    with Store.open("h", state_dir=tmp_path / "s") as store:
        assert store.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert store.conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_modes_are_0700_for_the_directory_and_0600_for_every_file(tmp_path: Path) -> None:
    state = tmp_path / "s"
    with Store.open("h", state_dir=state) as store:
        with store.transaction() as conn:
            conn.execute("INSERT INTO meta(key, value) VALUES ('probe', '1')")
        # The WAL and shared-memory files exist while the store is open.
        names = sorted(p.name for p in state.iterdir())
        assert "state.db" in names
        assert mode(state) == 0o700
        for name in names:
            assert mode(state / name) == 0o600, name


def test_a_loose_existing_database_is_tightened(tmp_path: Path) -> None:
    state = tmp_path / "s"
    with Store.open("h", state_dir=state):
        pass
    os.chmod(state / "state.db", 0o644)
    with Store.open("h", state_dir=state):
        assert mode(state / "state.db") == 0o600


def test_a_symlinked_database_is_refused(tmp_path: Path) -> None:
    state = tmp_path / "s"
    state.mkdir(mode=0o700)
    target = tmp_path / "elsewhere.db"
    target.write_bytes(b"")
    (state / "state.db").symlink_to(target)
    with pytest.raises(StateError) as err:
        Store.open("h", state_dir=state)
    assert err.value.reason == "unsafe_state_dir"
    assert target.read_bytes() == b""


def test_a_symlinked_wal_file_is_refused(tmp_path: Path) -> None:
    state = tmp_path / "s"
    with Store.open("h", state_dir=state):
        pass
    target = tmp_path / "elsewhere"
    target.write_bytes(b"")
    (state / "state.db-wal").unlink(missing_ok=True)
    (state / "state.db-wal").symlink_to(target)
    with pytest.raises(StateError) as err:
        Store.open("h", state_dir=state)
    assert err.value.reason == "unsafe_state_dir"


def test_an_unsafe_state_directory_is_refused(tmp_path: Path) -> None:
    state = tmp_path / "s"
    state.mkdir(mode=0o700)
    os.chmod(state, 0o770)
    with pytest.raises(StateError) as err:
        Store.open("h", state_dir=state)
    assert err.value.reason == "unsafe_state_dir"


def test_a_file_that_is_not_a_database_is_refused(tmp_path: Path) -> None:
    state = tmp_path / "s"
    state.mkdir(mode=0o700)
    (state / "state.db").write_bytes(b"this is not sqlite" * 100)
    os.chmod(state / "state.db", 0o600)
    with pytest.raises(StateError) as err:
        Store.open("h", state_dir=state)
    assert err.value.reason == "state_corrupt"


def test_a_foreign_database_without_meta_is_refused_untouched(tmp_path: Path) -> None:
    state = tmp_path / "s"
    state.mkdir(mode=0o700)
    with sqlite3.connect(state / "state.db") as conn:
        conn.execute("CREATE TABLE other (x)")
    os.chmod(state / "state.db", 0o600)
    with pytest.raises(StateError) as err:
        Store.open("h", state_dir=state)
    assert err.value.reason == "state_corrupt"
    assert tables(state / "state.db") == {"other"}


# --- instance --------------------------------------------------------------------------------


def test_a_different_instance_is_refused(tmp_path: Path) -> None:
    state = tmp_path / "s"
    with Store.open("host-a", state_dir=state):
        pass
    with pytest.raises(StateError) as err:
        Store.open("host-b", state_dir=state)
    assert err.value.reason == "instance_mismatch"
    with Store.open("host-a", state_dir=state) as store:
        assert store.meta("instance") == "host-a"


@pytest.mark.parametrize("bad", ["", "a b", "x" * 65, "a/b", "é", "a\nb", "host:1"])
def test_a_malformed_instance_is_refused_before_anything_is_created(
    tmp_path: Path, bad: str
) -> None:
    state = tmp_path / "s"
    with pytest.raises(StateError) as err:
        Store.open(bad, state_dir=state)
    assert err.value.reason == "state_invalid"
    assert not state.exists()


# --- migrations ------------------------------------------------------------------------------


def test_every_migration_statement_is_additive() -> None:
    assert SCHEMA_VERSION == len(MIGRATIONS) >= 1
    for statements in MIGRATIONS:
        for statement in statements:
            assert is_additive(statement), statement


@pytest.mark.parametrize(
    "statement",
    [
        "DROP TABLE work_items",
        "ALTER TABLE work_items DROP COLUMN title",
        "ALTER TABLE work_items RENAME TO x",
        "ALTER TABLE work_items RENAME COLUMN title TO t",
        "DELETE FROM meta",
        "UPDATE meta SET value = ''",
        "CREATE TABLE a (x); DROP TABLE a",
        "CREATE TABLE a (x) -- ; DROP TABLE b",
        "INSERT INTO meta VALUES (1, 2); DELETE FROM meta",
        "VACUUM",
        "",
    ],
)
def test_destructive_statements_are_not_additive(statement: str) -> None:
    assert not is_additive(statement)


def test_a_later_migration_applies_to_an_existing_store_and_keeps_its_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "s"
    with Store.open("h", state_dir=state) as store:
        first_id = store.store_id
        with store.transaction() as conn:
            conn.execute(
                "INSERT INTO work_items(id, site, key, phase, created, updated) "
                "VALUES ('s:K-1', 's', 'K-1', 'working', 't', 't')"
            )
    later = (*MIGRATIONS, ("ALTER TABLE work_items ADD COLUMN extra TEXT",))
    monkeypatch.setattr(store_module, "MIGRATIONS", later)
    monkeypatch.setattr(store_module, "SCHEMA_VERSION", len(later))
    with Store.open("h", state_dir=state) as store:
        assert store.schema_version == len(later)
        assert store.store_id == first_id
        row = store.conn.execute("SELECT id, extra FROM work_items").fetchone()
        assert tuple(row) == ("s:K-1", None)


def test_a_non_additive_migration_is_refused_and_leaves_the_store_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "s"
    with Store.open("h", state_dir=state):
        pass
    later = (*MIGRATIONS, ("DROP TABLE links",))
    monkeypatch.setattr(store_module, "MIGRATIONS", later)
    monkeypatch.setattr(store_module, "SCHEMA_VERSION", len(later))
    with pytest.raises(StateError) as err:
        Store.open("h", state_dir=state)
    assert err.value.reason == "migration_invalid"
    assert "links" in tables(state / "state.db")


def test_a_failing_migration_rolls_back_completely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "s"
    with Store.open("h", state_dir=state):
        pass
    later = (
        *MIGRATIONS,
        ("CREATE TABLE half (x)", "ALTER TABLE no_such_table ADD COLUMN y TEXT"),
    )
    monkeypatch.setattr(store_module, "MIGRATIONS", later)
    monkeypatch.setattr(store_module, "SCHEMA_VERSION", len(later))
    with pytest.raises(StateError) as err:
        Store.open("h", state_dir=state)
    assert err.value.reason == "state_io"
    assert "half" not in tables(state / "state.db")
    monkeypatch.undo()
    with Store.open("h", state_dir=state) as store:
        assert store.schema_version == SCHEMA_VERSION


def test_a_newer_database_is_refused_and_left_alone(tmp_path: Path) -> None:
    state = tmp_path / "s"
    with Store.open("h", state_dir=state):
        pass
    db = state / "state.db"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE meta SET value = ? WHERE key = 'schema_version'", (str(SCHEMA_VERSION + 1),)
        )
        conn.execute("CREATE TABLE from_the_future (x)")
    before = db.read_bytes()
    with pytest.raises(StateError) as err:
        Store.open("h", state_dir=state)
    assert err.value.reason == "schema_newer"
    assert str(SCHEMA_VERSION + 1) in str(err.value)
    assert db.read_bytes() == before
    assert "from_the_future" in tables(db)


@pytest.mark.parametrize("bad", ["", "abc", "-1", "1.5", "99999999999999999999"])
def test_a_malformed_schema_version_is_corrupt(tmp_path: Path, bad: str) -> None:
    state = tmp_path / "s"
    with Store.open("h", state_dir=state):
        pass
    with sqlite3.connect(state / "state.db") as conn:
        conn.execute("UPDATE meta SET value = ? WHERE key = 'schema_version'", (bad,))
    with pytest.raises(StateError) as err:
        Store.open("h", state_dir=state)
    assert err.value.reason in {"state_corrupt", "schema_newer"}


# --- transactions ----------------------------------------------------------------------------


def test_transaction_commits_and_rolls_back(tmp_path: Path) -> None:
    with Store.open("h", state_dir=tmp_path / "s") as store:
        with store.transaction() as conn:
            conn.execute("INSERT INTO meta(key, value) VALUES ('a', '1')")
        with pytest.raises(RuntimeError), store.transaction() as conn:
            conn.execute("INSERT INTO meta(key, value) VALUES ('b', '2')")
            raise RuntimeError("boom")
        assert store.meta("a") == "1"
        assert store.meta("b") is None


def test_foreign_keys_hold(tmp_path: Path) -> None:
    with Store.open("h", state_dir=tmp_path / "s") as store:
        with pytest.raises(sqlite3.IntegrityError), store.transaction() as conn:
            conn.execute("INSERT INTO links(work_id, pr_id, created) VALUES ('s:none', 'p', 't')")


def test_a_closed_store_refuses_use(tmp_path: Path) -> None:
    store = Store.open("h", state_dir=tmp_path / "s")
    store.close()
    store.close()
    with pytest.raises(StateError) as err, store.transaction():
        pass
    assert err.value.reason == "state_io"
