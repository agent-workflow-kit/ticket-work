"""Leases (docs/interface.md, Concurrency): the sync lease and one ticket lease per work id.

A lease row records the holder's PID, its process start time and the boot id, and the time it was
taken. There is no heartbeat and no expiry: a lease is taken over only when its holder is dead
(the PID is gone, or its start time or the boot id differs), never on age. A lease held longer
than four times ``claim.orphan_after`` is reported by ``Leases.held_too_long`` and left alone.

``Leases.acquire(kind, key, timeout=...)``
    A ``Lease``, or ``StateError`` (``busy``, or ``timeout_reason``) after the wait.
``Leases.acquire_sync()``
    The sync lease, or ``None`` when another live ``sync`` holds it; that second ``sync`` sets the
    store flag ``sync_rerun`` in the same transaction. ``Lease.release_sync()`` reads and clears
    the flag in the transaction that releases the lease and returns whether it was set.
``Store.transaction(lease, ...)``
    Verifies the lease inside the write transaction (``lease_lost``).
"""

from __future__ import annotations

import os
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType

from .gateway import Gateway, GatewayError, GatewayTimeout
from .statedir import StateError
from .store import Store

KINDS = ("sync", "ticket")
POLL_SECONDS = 0.1
HELD_LONG_FACTOR = 4
_PROC = Path("/proc")


def read_proc_start(stat_line: str) -> str | None:
    """The start time (field 22, in clock ticks since boot) from the text of ``/proc/PID/stat``;
    ``None`` for an unparsable line or a process that is a zombie or dead. The command name is
    in parentheses and may itself hold spaces and parentheses, so the line is split after the last
    closing parenthesis."""
    end = stat_line.rfind(")")
    if end < 0:
        return None
    rest = stat_line[end + 1 :].split()
    if len(rest) < 20 or rest[0] in ("Z", "X"):
        return None
    return rest[19] if rest[19].isdigit() else None


class ProcessProbe:
    """Process facts the leases need. Linux and WSL read ``/proc``; macOS asks ``ps`` and
    ``sysctl`` through the gateway."""

    def __init__(self, gateway: Gateway | None = None) -> None:
        self._gateway = gateway

    @property
    def gateway(self) -> Gateway:
        if self._gateway is None:
            self._gateway = Gateway()
        return self._gateway

    def start_of(self, pid: int) -> str | None:
        """An opaque start-time token of process ``pid``, or ``None`` when it is gone."""
        if (_PROC / "self" / "stat").exists():
            try:
                return read_proc_start((_PROC / str(pid) / "stat").read_text(encoding="utf-8"))
            except (FileNotFoundError, ProcessLookupError):
                return None
            except OSError as exc:
                raise StateError("state_io", "cannot read the process table") from exc
        out = self._run(["/bin/ps", "-o", "lstart=", "-p", str(pid)])
        return out or None

    def boot_id(self) -> str:
        path = _PROC / "sys" / "kernel" / "random" / "boot_id"
        try:
            return path.read_text(encoding="ascii").strip()
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise StateError("state_io", "cannot read the boot id") from exc
        out = self._run(["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"])
        if not out:
            raise StateError("state_io", "cannot determine the boot id")
        return out

    def _run(self, argv: list[str]) -> str:
        try:
            result = self.gateway.run(argv, timeout=10)
        except (OSError, GatewayError, GatewayTimeout) as exc:
            raise StateError("state_io", "cannot read the process table") from exc
        return result.stdout.strip() if result.exit_code == 0 else ""


@dataclass(frozen=True)
class LeaseInfo:
    kind: str
    key: str
    pid: int
    pid_start: str
    boot_id: str
    taken_at: float
    generation: int
    alive: bool
    age_s: float


class Lease:
    """A held lease. ``verify`` is called by ``Store.transaction``."""

    def __init__(
        self,
        store: Store,
        kind: str,
        key: str,
        pid: int,
        pid_start: str,
        boot_id: str,
        generation: int,
    ) -> None:
        self.store = store
        self.kind = kind
        self.key = key
        self.pid = pid
        self.pid_start = pid_start
        self.boot_id = boot_id
        self.generation = generation

    _MATCH = "kind = ? AND key = ? AND pid = ? AND pid_start = ? AND boot_id = ? AND generation = ?"

    def _args(self) -> tuple[object, ...]:
        return (self.kind, self.key, self.pid, self.pid_start, self.boot_id, self.generation)

    def verify(self, conn: sqlite3.Connection) -> None:
        row = conn.execute(f"SELECT 1 FROM leases WHERE {self._MATCH}", self._args()).fetchone()
        if row is None:
            raise StateError("lease_lost", "the lease is no longer held by this process")

    def release(self) -> None:
        """Give the lease up; a no-op when it was already released or taken over."""
        with self.store.transaction() as conn:
            conn.execute(f"DELETE FROM leases WHERE {self._MATCH}", self._args())

    def release_sync(self) -> bool:
        """Release the sync lease and return whether ``sync_rerun`` was set (clearing it, in the
        same transaction). ``lease_lost`` when the lease was taken over."""
        with self.store.transaction(self) as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = 'sync_rerun'").fetchone()
            conn.execute("UPDATE meta SET value = '0' WHERE key = 'sync_rerun'")
            conn.execute(f"DELETE FROM leases WHERE {self._MATCH}", self._args())
        return row is not None and row[0] == "1"

    def __enter__(self) -> Lease:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()


class Leases:
    def __init__(
        self,
        store: Store,
        probe: ProcessProbe | None = None,
        *,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.store = store
        self.probe = probe or ProcessProbe()
        self._clock = clock
        self._sleep = sleep

    # --- liveness -------------------------------------------------------------------------------

    def _alive(self, pid: int, pid_start: str, boot_id: str) -> bool:
        if boot_id != self.probe.boot_id():
            return False
        current = self.probe.start_of(pid)
        return current is not None and current == pid_start

    def info(self, kind: str, key: str) -> LeaseInfo | None:
        row = self.store.conn.execute(
            "SELECT pid, pid_start, boot_id, taken_at, generation FROM leases "
            "WHERE kind = ? AND key = ?",
            (kind, key),
        ).fetchone()
        if row is None:
            return None
        pid, start, boot, taken_at, generation = row
        return LeaseInfo(
            kind, key, pid, start, boot, taken_at, generation,
            self._alive(pid, start, boot), self._clock() - taken_at,
        )  # fmt: skip

    def held_too_long(self, info: LeaseInfo, orphan_after_s: float) -> bool:
        """True for a lease whose live holder has held it for more than four times
        ``claim.orphan_after``: reported (``sync_failed``, ``lease_held_long``), never taken."""
        return info.alive and info.age_s > HELD_LONG_FACTOR * orphan_after_s

    # --- taking ---------------------------------------------------------------------------------

    def _take(self, conn: sqlite3.Connection, kind: str, key: str) -> Lease | None:
        """Inside a transaction: take the lease unless a live holder has it."""
        pid = os.getpid()
        start = self.probe.start_of(pid)
        if start is None:
            raise StateError("state_io", "cannot read this process's start time")
        boot = self.probe.boot_id()
        row = conn.execute(
            "SELECT pid, pid_start, boot_id, generation FROM leases WHERE kind = ? AND key = ?",
            (kind, key),
        ).fetchone()
        now = self._clock()
        if row is None:
            generation = 1
            conn.execute(
                "INSERT INTO leases(kind, key, pid, pid_start, boot_id, taken_at, generation) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (kind, key, pid, start, boot, now, generation),
            )
        else:
            if self._alive(row[0], row[1], row[2]):
                return None
            generation = row[3] + 1
            conn.execute(
                "UPDATE leases SET pid = ?, pid_start = ?, boot_id = ?, taken_at = ?, "
                "generation = ? WHERE kind = ? AND key = ?",
                (pid, start, boot, now, generation, kind, key),
            )
        return Lease(self.store, kind, key, pid, start, boot, generation)

    def acquire(
        self, kind: str, key: str, *, timeout: float, timeout_reason: str = "busy"
    ) -> Lease:
        """Take the lease, waiting up to ``timeout`` seconds for a live holder."""
        if kind not in KINDS or not isinstance(key, str):
            raise StateError("state_invalid", "unknown lease kind")
        deadline = self._clock() + timeout
        while True:
            with self.store.transaction() as conn:
                lease = self._take(conn, kind, key)
            if lease is not None:
                return lease
            remaining = deadline - self._clock()
            if remaining <= 0:
                raise StateError(timeout_reason, f"the {kind} lease is held by another process")
            self._sleep(min(POLL_SECONDS, remaining))

    def acquire_sync(self) -> Lease | None:
        """The sync lease; ``None`` (after setting ``sync_rerun``) when a live ``sync`` holds it."""
        with self.store.transaction() as conn:
            lease = self._take(conn, "sync", "")
            if lease is None:
                conn.execute("UPDATE meta SET value = '1' WHERE key = 'sync_rerun'")
            else:
                conn.execute("UPDATE meta SET value = '0' WHERE key = 'sync_rerun'")
        return lease
