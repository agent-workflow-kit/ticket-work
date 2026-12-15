"""SIGHUP, SIGINT and SIGTERM end ``browse`` with 129, 130 and 143 (docs/design/browse-tui.md,
T-2). The handler only records the signal; the app polls the record on a timer and ends through
its normal exit, which restores the terminal."""

from __future__ import annotations

import contextlib
import signal
from collections.abc import Iterator
from types import FrameType
from typing import Any

SIGNALS = tuple(
    getattr(signal, name) for name in ("SIGINT", "SIGHUP", "SIGTERM") if hasattr(signal, name)
)


class Interrupt:
    """The first signal received, if any."""

    def __init__(self) -> None:
        self.received: int | None = None

    @property
    def exit_code(self) -> int | None:
        return None if self.received is None else 128 + self.received

    def _record(self, signum: int, frame: FrameType | None) -> None:
        if self.received is None:  # the first one decides
            self.received = signum

    @contextlib.contextmanager
    def installed(self) -> Iterator[None]:
        """Handlers for the three signals while the block runs; the previous ones come back."""
        previous: dict[int, Any] = {}
        for signum in SIGNALS:
            try:
                previous[signum] = signal.signal(signum, self._record)
            except ValueError:  # not the main thread
                pass
        try:
            yield
        finally:
            for signum, old in previous.items():
                signal.signal(signum, old)
