"""When ``browse`` re-reads the store (docs/design/browse-tui.md, Read path and refresh): a tick
checks the modification time and size of ``state.db`` and its ``-wal`` file with a stat and asks for
a read only when one changed, or when the backstop (30 seconds) passed since the last read. An idle
store therefore costs one stat per interval and no read. The decision is pure: the clock and the
stat come in as arguments, so tests drive it without sleeping. No Textual import.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from pathlib import Path

from .. import durations

DB_NAME = "state.db"
WAL_NAME = "state.db-wal"
BACKSTOP_SECONDS = 30.0
MIN_INTERVAL = 1.0
MAX_INTERVAL = 86400.0

_FileSignature = tuple[int, int] | None  # (mtime in ns, size), None when the file is absent
Signature = tuple[_FileSignature, _FileSignature]
_ZERO = re.compile(r"0(ms|s|m|h|d|w)?")


def interval_seconds(configured: object) -> float | None:
    """``browse.refresh_interval`` in seconds, or ``None`` for off. ``0`` (or ``0s``) is off; the
    documented range is 1 second to 1 day. The configuration schema refuses anything else, so a
    value outside the range here (an unvalidated caller) is off, never a faster poll."""
    if isinstance(configured, bool):
        return None
    if isinstance(configured, int):
        return None  # only 0 is a valid number, and it is off
    if not isinstance(configured, str) or _ZERO.fullmatch(configured):
        return None
    parsed = durations.parse_duration(configured)
    if parsed is None:
        return None
    seconds = parsed.total_seconds()
    return seconds if MIN_INTERVAL <= seconds <= MAX_INTERVAL else None


def _signature(path: Path) -> _FileSignature:
    try:
        info = os.lstat(path)  # lstat: a symbolic link is never followed
    except OSError:
        return None
    return (info.st_mtime_ns, info.st_size)


def stat_signature(directory: Path) -> Signature:
    """The signature of ``state.db`` and its ``-wal`` file in ``directory``; two stats, no read."""
    return (_signature(directory / DB_NAME), _signature(directory / WAL_NAME))


class Refresher:
    """The decision of a tick. ``interval`` is in seconds (``None``: the periodic read is off, only
    a forced one happens). Call ``begin_read`` whenever a read starts (a tick, ``r``, an action) and
    ``read_failed`` / ``read_succeeded`` when it ends."""

    def __init__(
        self,
        interval: float | None,
        stat: Callable[[], Signature],
        *,
        backstop: float = BACKSTOP_SECONDS,
    ) -> None:
        self._interval = interval
        self._stat = stat
        self._backstop = backstop
        self._signature: Signature | None = None
        self._last_read: float | None = None
        self._last_check: float | None = None
        self._retry = False

    @property
    def enabled(self) -> bool:
        return self._interval is not None

    def begin_read(self, now: float) -> None:
        """A read starts: remember the signature before it, so a change during the read is seen by
        the next tick."""
        self._signature = self._stat()
        self._last_read = now
        self._last_check = now

    def read_failed(self) -> None:
        self._retry = True  # the next interval tries again

    def read_succeeded(self) -> None:
        self._retry = False

    def due(self, now: float) -> bool:
        """Whether this tick should read. At most one stat per interval."""
        if self._interval is None:
            return False
        if self._last_check is not None and not self._last_check <= now:
            self._last_check = now  # the clock went backwards: start counting again
        if self._last_check is not None and now - self._last_check < self._interval:
            return False
        self._last_check = now
        changed = self._stat() != self._signature
        if self._retry or changed:
            return True
        return self._last_read is None or now - self._last_read >= self._backstop
