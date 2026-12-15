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

    def pending(self) -> int | None:
        """The signal recorded so far, for the wait of a terminal child (it polls this)."""
        return self.received

    def _record(self, signum: int, frame: FrameType | None) -> None:
        self.record(signum)

    def record(self, signum: int) -> None:
        """Record a signal (the first one decides). Also for an end that no signal announced, such
        as the hangup of the terminal that the gateway found while a child ran."""
        if self.received is None:
            self.received = signum

    @staticmethod
    def _nothing(signum: int, frame: FrameType | None) -> None:
        """A handler that does nothing (not SIG_IGN: an ignored signal is inherited by a child)."""

    @contextlib.contextmanager
    def child_running(self) -> Iterator[None]:
        """While a terminal child runs, a SIGINT sent to the browse does nothing (a real Ctrl-C
        reaches the child's foreground group); SIGHUP and SIGTERM still record, and the wait
        forwards them. The recording handler comes back after (A-4)."""
        if not hasattr(signal, "SIGINT"):
            yield
            return
        try:
            previous = signal.signal(signal.SIGINT, self._nothing)
        except ValueError:  # not the main thread
            yield
            return
        try:
            yield
        finally:
            signal.signal(signal.SIGINT, previous)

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
