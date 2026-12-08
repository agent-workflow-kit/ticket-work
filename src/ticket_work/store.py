"""``state.db``: the SQLite store, in WAL mode, with additive-only migrations.

Rules: docs/interface.md "Files", "Concurrency", "Upgrades" and the configuration entry
``instance``; tables: docs/design.md "Data model".

``Store.open(instance, state_dir=None)``
    Open (and on first run create) ``<state dir>/state.db``. The directory is checked by
    ``statedir.open_state_dir`` (the one copy of that logic); the database and its WAL files are
    mode 0600. A database whose schema is newer than this tool raises ``StateError`` with reason
    ``schema_newer`` before anything is changed; a database created for another ``instance``
    raises ``instance_mismatch``.

``Store.transaction(*leases)``
    ``BEGIN IMMEDIATE``; each lease is verified inside the transaction (``lease_lost`` otherwise),
    so a write never lands after the lease was taken over.

Migrations are lists of single SQL statements. A statement must be additive (``CREATE TABLE``,
``CREATE INDEX``, ``ALTER TABLE ... ADD COLUMN``, ``INSERT``); one that is not is refused.
"""

from __future__ import annotations

import os
import re
import secrets
import sqlite3
import stat
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import TracebackType
from typing import Protocol

from .statedir import StateError, open_state_dir, state_dir_path

DB_FILE = "state.db"
INSTANCE_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_B32 = "abcdefghijklmnopqrstuvwxyz234567"
BUSY_TIMEOUT_SECONDS = 10.0
_sleep = time.sleep
_monotonic = time.monotonic

MIGRATIONS: tuple[tuple[str, ...], ...] = (
    # Version 1: the data model (docs/design.md, Data model). Structured values are JSON text.
    (
        "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
        """CREATE TABLE work_items (
            id TEXT PRIMARY KEY,
            site TEXT NOT NULL,
            key TEXT NOT NULL,
            requested_keys TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(requested_keys)),
            board TEXT,
            title TEXT,
            phase TEXT NOT NULL,
            repo TEXT,
            branch TEXT,
            base TEXT,
            claim TEXT CHECK (claim IS NULL OR json_valid(claim)),
            previous TEXT CHECK (previous IS NULL OR json_valid(previous)),
            intent TEXT CHECK (intent IS NULL OR json_valid(intent)),
            start_assignee TEXT,
            started_status TEXT,
            last_written_status TEXT,
            run_started_at TEXT,
            steps TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(steps)),
            job TEXT CHECK (job IS NULL OR json_valid(job)),
            agent TEXT CHECK (agent IS NULL OR json_valid(agent)),
            attention TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(attention)),
            cleanup_teardown TEXT NOT NULL DEFAULT 'not_needed',
            cleanup_claim TEXT NOT NULL DEFAULT 'released',
            restore_state TEXT NOT NULL DEFAULT 'none',
            last_report TEXT CHECK (last_report IS NULL OR json_valid(last_report)),
            last_artifact TEXT CHECK (last_artifact IS NULL OR json_valid(last_artifact)),
            rejected_claims TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(rejected_claims)),
            merge_wait TEXT,
            settings TEXT CHECK (settings IS NULL OR json_valid(settings)),
            run_token TEXT,
            pending_answer TEXT,
            store_id TEXT,
            created TEXT NOT NULL,
            updated TEXT NOT NULL
        )""",
        "CREATE INDEX work_items_key ON work_items(site, key)",
        """CREATE TABLE links (
            work_id TEXT NOT NULL REFERENCES work_items(id),
            pr_id TEXT NOT NULL,
            repo_id TEXT,
            url TEXT,
            tier TEXT,
            facts TEXT CHECK (facts IS NULL OR json_valid(facts)),
            created TEXT NOT NULL,
            PRIMARY KEY (work_id, pr_id)
        )""",
        """CREATE TABLE pending (
            id TEXT PRIMARY KEY,
            work_id TEXT NOT NULL REFERENCES work_items(id),
            action TEXT NOT NULL,
            event TEXT,
            status TEXT NOT NULL DEFAULT 'open',
            plan_sha256 TEXT,
            launch_sha256 TEXT,
            summary TEXT,
            details TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(details)),
            created TEXT NOT NULL,
            expires TEXT,
            resolved TEXT
        )""",
        "CREATE INDEX pending_work ON pending(work_id, status)",
        """CREATE TABLE events (
            work_id TEXT NOT NULL REFERENCES work_items(id),
            event TEXT NOT NULL,
            event_key TEXT NOT NULL,
            outcome TEXT,
            reason TEXT,
            rule_hash TEXT,
            seen_status TEXT,
            pending_id TEXT,
            ts TEXT NOT NULL,
            PRIMARY KEY (work_id, event, event_key)
        )""",
        """CREATE TABLE outbox (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id TEXT NOT NULL UNIQUE,
            hook TEXT NOT NULL,
            payload TEXT NOT NULL CHECK (json_valid(payload)),
            audit TEXT CHECK (audit IS NULL OR json_valid(audit)),
            status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0,
            created TEXT NOT NULL
        )""",
        """CREATE TABLE leases (
            kind TEXT NOT NULL CHECK (kind IN ('sync', 'ticket')),
            key TEXT NOT NULL,
            pid INTEGER NOT NULL,
            pid_start TEXT NOT NULL,
            boot_id TEXT NOT NULL,
            taken_at REAL NOT NULL,
            generation INTEGER NOT NULL,
            PRIMARY KEY (kind, key)
        )""",
        "INSERT INTO meta(key, value) VALUES ('sync_rerun', '0')",
    ),
    # Version 2: the fields the read side prints that version 1 had no column for (link state,
    # whether the link counts, the label sync flag and the display repository; the actor, rule
    # and escalating hook of a pending record; the rule of an event).
    (
        "ALTER TABLE links ADD COLUMN state TEXT NOT NULL DEFAULT 'linked'",
        "ALTER TABLE links ADD COLUMN counts INTEGER NOT NULL DEFAULT 1",
        "ALTER TABLE links ADD COLUMN label_synced INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE links ADD COLUMN repo_display TEXT",
        "ALTER TABLE pending ADD COLUMN actor TEXT NOT NULL DEFAULT 'auto:unknown'",
        "ALTER TABLE pending ADD COLUMN rule TEXT",
        "ALTER TABLE pending ADD COLUMN escalated_by TEXT",
        "ALTER TABLE events ADD COLUMN rule TEXT",
    ),
    # Version 3: what the start order stores with a write-ahead or pending item and a work item
    # had no column for: the plan hashes (JSON, step to hash) and the launch summary hash.
    (
        "ALTER TABLE work_items ADD COLUMN plan_sha256 TEXT",
        "ALTER TABLE work_items ADD COLUMN launch_sha256 TEXT",
    ),
)
SCHEMA_VERSION = len(MIGRATIONS)

_IDENT = r'(?:\w+|"q")'
_ADDITIVE = re.compile(
    rf"""^\s*(
        CREATE\s+(UNIQUE\s+)?(TABLE|INDEX)\s
      | ALTER\s+TABLE\s+({_IDENT}\s*\.\s*)?{_IDENT}\s+ADD\s+(COLUMN\s+)?
      | INSERT\s+INTO\s
    )""",
    re.IGNORECASE | re.VERBOSE,
)
_FORBIDDEN_WORD = re.compile(
    r"\b(DROP|RENAME|DELETE|UPDATE|REPLACE|VACUUM|DETACH)\b", re.IGNORECASE
)
# Single-quoted literals ('' escapes) and double-quoted identifiers, found left to right so that
# one kind of quote cannot hide the other.
_QUOTED = re.compile(r"""'(?:[^']|'')*'|"(?:[^"]|"")*\"""")
_REFERENTIAL = re.compile(
    r"\bON\s+(?:DELETE|UPDATE)\s+(?:SET\s+NULL|SET\s+DEFAULT|CASCADE|RESTRICT|NO\s+ACTION)\b",
    re.IGNORECASE,
)
_REPLACE_CALL = re.compile(r"(\bOR\s+)?\bREPLACE\s*\(", re.IGNORECASE)


def _mask_quoted(statement: str) -> str:
    return _QUOTED.sub(lambda m: "'s'" if m.group(0)[0] == "'" else '"q"', statement)


def is_additive(statement: str) -> bool:
    """True for exactly one additive statement (no second statement, no comment tricks).

    Quoted literals and identifiers are masked first, so a ``;``, ``--`` or deny word inside one
    is harmless and one cannot hide a real second statement. When in doubt the statement is refused.
    """
    if "\x00" in statement:
        return False
    masked = _mask_quoted(statement)
    if "`" in masked or "[" in masked:
        return False  # other identifier quoting styles can hide quotes
    if "'" in masked.replace("'s'", "") or '"' in masked.replace('"q"', ""):
        return False  # an unterminated literal or identifier
    if ";" in masked or "--" in masked or "/*" in masked:
        return False
    if _ADDITIVE.match(masked) is None:
        return False
    masked = _REFERENTIAL.sub(" ", masked)
    # the replace() function is allowed; INSERT OR REPLACE is not
    masked = _REPLACE_CALL.sub(lambda m: m.group(0) if m.group(1) else "(", masked)
    return _FORBIDDEN_WORD.search(masked) is None


class StoreLease(Protocol):
    """What a transaction needs of a lease (implemented by ``leases.Lease``)."""

    def verify(self, conn: sqlite3.Connection) -> None: ...


def _new_store_id() -> str:
    return "".join(secrets.choice(_B32) for _ in range(26))


def _io(exc: BaseException) -> StateError:
    return StateError("state_io", f"the state database failed: {type(exc).__name__}")


def _open_db_file(dir_fd: int, directory: Path, *, create: bool = True) -> Path:
    """Create (only with ``create``) or check ``state.db`` (never through a symbolic link) and its
    sidecar files."""
    for suffix in ("", "-wal", "-shm", "-journal"):
        name = DB_FILE + suffix
        try:
            info = os.lstat(name, dir_fd=dir_fd)
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise StateError("unsafe_state_dir", f"{name} is not a regular file of this user")
    try:
        fd = os.open(
            DB_FILE,
            os.O_RDWR | (os.O_CREAT if create else 0) | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=dir_fd,
        )
    except FileNotFoundError as exc:
        if create:
            raise StateError("unsafe_state_dir", f"{DB_FILE} cannot be opened safely") from exc
        # a read-only caller found the file gone since it looked: do not create it
        raise StateError("state_io", f"{DB_FILE} does not exist") from exc
    except OSError as exc:
        raise StateError("unsafe_state_dir", f"{DB_FILE} cannot be opened safely") from exc
    try:
        os.fchmod(fd, 0o600)
    except OSError as exc:
        raise _io(exc) from exc
    finally:
        os.close(fd)
    return directory / DB_FILE


def _tighten_sidecars(path: Path) -> None:
    for suffix in ("-wal", "-shm"):
        try:
            os.chmod(str(path) + suffix, 0o600, follow_symlinks=False)
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise _io(exc) from exc


def _enable_wal(conn: sqlite3.Connection) -> None:
    """Switch to WAL; the pragma ignores busy_timeout, so retry while another opener holds it."""
    if str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal":
        return
    deadline = _monotonic() + BUSY_TIMEOUT_SECONDS
    while True:
        try:
            mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
            break
        except sqlite3.OperationalError as exc:
            text = str(exc).lower()
            if ("locked" not in text and "busy" not in text) or _monotonic() >= deadline:
                raise
            _sleep(0.01)
    if str(mode).lower() != "wal":
        raise StateError("state_io", "the state database cannot use WAL mode")


def _stored_version(conn: sqlite3.Connection) -> int:
    """0 for an empty database; ``state_corrupt`` for one that is not ours."""
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if not names:
        return 0
    if "meta" not in names:
        raise StateError("state_corrupt", "state.db is not a ticket-work database")
    row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    if row is None or not re.fullmatch(r"[0-9]{1,6}", str(row[0])):
        raise StateError("state_corrupt", "state.db has no valid schema version")
    return int(row[0])


def _newer(found: int) -> StateError:
    return StateError(
        "schema_newer",
        f"state.db has schema version {found}, newer than the {SCHEMA_VERSION} this "
        "ticket-work knows; upgrade ticket-work",
    )


class Store:
    """An open state database. Use ``Store.open``; close with ``close`` or ``with``."""

    def __init__(self, conn: sqlite3.Connection, path: Path, instance: str, store_id: str) -> None:
        self._conn: sqlite3.Connection | None = conn
        self.path = path
        self.instance = instance
        self.store_id = store_id

    @classmethod
    def open(cls, instance: str, *, state_dir: Path | None = None, create: bool = True) -> Store:
        if not isinstance(instance, str) or not INSTANCE_RE.fullmatch(instance):
            raise StateError("state_invalid", "the instance is not valid")
        directory = state_dir if state_dir is not None else state_dir_path()
        dir_fd = open_state_dir(directory, create=create)
        try:
            path = _open_db_file(dir_fd, directory, create=create)
        finally:
            os.close(dir_fd)
        try:
            conn = sqlite3.connect(
                path, timeout=BUSY_TIMEOUT_SECONDS, isolation_level=None, check_same_thread=True
            )
        except sqlite3.Error as exc:
            raise _io(exc) from exc
        try:
            store_id = cls._prepare(conn, instance)
            _tighten_sidecars(path)
        except BaseException:
            conn.close()
            raise
        return cls(conn, path, instance, store_id)

    @staticmethod
    def _prepare(conn: sqlite3.Connection, instance: str) -> str:
        try:
            version = _stored_version(conn)
            if version > SCHEMA_VERSION:
                raise _newer(version)
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA trusted_schema = OFF")
            _enable_wal(conn)
            conn.execute("BEGIN IMMEDIATE")
            try:
                version = _stored_version(conn)  # another process may have migrated meanwhile
                if version > SCHEMA_VERSION:
                    raise _newer(version)
                for number in range(version + 1, SCHEMA_VERSION + 1):
                    for statement in MIGRATIONS[number - 1]:
                        if not is_additive(statement):
                            raise StateError(
                                "migration_invalid", f"migration {number} is not additive"
                            )
                        conn.execute(statement)
                    conn.execute(
                        "INSERT INTO meta(key, value) VALUES ('schema_version', ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (str(number),),
                    )
                conn.execute(
                    "INSERT OR IGNORE INTO meta(key, value) VALUES ('store_id', ?)",
                    (_new_store_id(),),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO meta(key, value) VALUES ('instance', ?)", (instance,)
                )
                stored = conn.execute("SELECT value FROM meta WHERE key = 'instance'").fetchone()[0]
                if stored != instance:
                    raise StateError(
                        "instance_mismatch",
                        "this state directory was created for another instance; "
                        "use that instance or a different state directory",
                    )
                store_id = conn.execute("SELECT value FROM meta WHERE key = 'store_id'").fetchone()[
                    0
                ]
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        except sqlite3.DatabaseError as exc:
            if "not a database" in str(exc) or "malformed" in str(exc):
                raise StateError("state_corrupt", "state.db is not a valid database") from exc
            raise _io(exc) from exc
        return str(store_id)

    # --- use ------------------------------------------------------------------------------------

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise StateError("state_io", "the state database is closed")
        return self._conn

    @property
    def holder(self) -> str:
        """The claim holder ``ticket-work:<instance>:<store id>``."""
        return f"ticket-work:{self.instance}:{self.store_id}"

    @property
    def schema_version(self) -> int:
        return int(self.meta("schema_version") or 0)

    def meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else str(row[0])

    @contextmanager
    def transaction(self, *leases: StoreLease) -> Iterator[sqlite3.Connection]:
        """One write transaction; every lease must still be held inside it."""
        conn = self.conn
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.Error as exc:
            raise _io(exc) from exc
        try:
            for lease in leases:
                lease.verify(conn)
            yield conn
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        try:
            conn.execute("COMMIT")
        except sqlite3.Error as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise _io(exc) from exc

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> Store:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()
