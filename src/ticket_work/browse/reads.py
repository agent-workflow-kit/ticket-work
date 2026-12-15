"""The read worker of ``browse`` (docs/design/browse-tui.md, Read path and refresh): a read runs in
a thread of its own so the screen never blocks, its answer is collected by the screen's timer (the
thread never touches the screen), an answer that comes after a newer one of the same kind is
dropped, a failure is a short code and never an exception, and ``stop`` joins every thread. No
Textual import.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..gateway import STOP_GRACE_SECONDS

# longer than the grace a child gets between SIGTERM and SIGKILL, so a child that ignores SIGTERM is
# killed before the join gives up (and browse exits with no child left behind)
JOIN_SECONDS = STOP_GRACE_SECONDS + 3.0
_CODE = re.compile(r"[a-z][a-z0-9_]{0,39}")


def error_code(exc: BaseException) -> str:
    """The short code a failed read shows: the ``reason`` of the store's or the query's own error
    when it is a plain snake_case word, else ``internal``. Never the message (it may hold text)."""
    reason = getattr(exc, "reason", None)
    if isinstance(reason, str) and _CODE.fullmatch(reason):
        return reason
    return "internal"


@dataclass(frozen=True)
class Result:
    kind: str
    seq: int
    key: str | None
    value: Any
    error: str | None  # a code when the read failed


class Reads:
    """Run reads off the screen's thread. ``kind`` names a stream of reads (``rows``, ``detail``);
    sequence numbers are per kind."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._results: list[Result] = []
        self._threads: list[tuple[str, str | None, threading.Thread]] = []
        self._submitted: dict[str, int] = {}
        self._delivered: dict[str, int] = {}
        self._stopped = False

    def submit(self, kind: str, read: Callable[[], Any], key: str | None = None) -> int:
        """Start ``read`` in a thread; 0 (and nothing started) once stopped. A thread that cannot
        be started answers at once with the code ``internal``."""
        with self._lock:
            if self._stopped:
                return 0
            seq = self._submitted.get(kind, 0) + 1
            self._submitted[kind] = seq
            thread = threading.Thread(
                target=self._run,
                args=(kind, seq, key, read),
                name=f"browse-read-{kind}",
                daemon=True,
            )
            self._threads = [(k, c, t) for k, c, t in self._threads if t.is_alive()]
            try:
                thread.start()
            except Exception:  # no thread to start: the read answers with a code, never raises
                self._results.append(Result(kind, seq, key, None, "internal"))
                return seq
            self._threads.append((kind, key, thread))
        return seq

    def _run(self, kind: str, seq: int, key: str | None, read: Callable[[], Any]) -> None:
        try:
            result = Result(kind, seq, key, read(), None)
        except Exception as exc:  # a failing read is a code, never a crash
            result = Result(kind, seq, key, None, error_code(exc))
        with self._lock:
            if not self._stopped:
                self._results.append(result)

    def poll(self) -> list[Result]:
        """The answers that arrived, oldest first, without any that came after a newer one of the
        same kind was already delivered."""
        with self._lock:
            arrived, self._results = self._results, []
            out: list[Result] = []
            for result in arrived:
                if result.seq < self._delivered.get(result.kind, 0):
                    continue
                self._delivered[result.kind] = result.seq
                out.append(result)
            return out

    def busy(self, kind: str, key: str | None = None, *, any_key: bool = True) -> bool:
        """Whether a read of this kind (and, with ``any_key=False``, of this key) has not been
        collected yet."""

        def wanted(read_kind: str, read_key: str | None) -> bool:
            return read_kind == kind and (any_key or read_key == key)

        with self._lock:
            running = any(wanted(k, c) and t.is_alive() for k, c, t in self._threads)
            return running or any(wanted(r.kind, r.key) for r in self._results)

    @property
    def alive(self) -> int:
        with self._lock:
            return sum(1 for _, _, t in self._threads if t.is_alive())

    def stop(self, timeout: float = JOIN_SECONDS) -> bool:
        """Start nothing more, drop what has not been collected and join the threads (``timeout``
        seconds in all). True when none is left; a thread that does not end is reported, never
        killed. May be called again."""
        with self._lock:
            self._stopped = True
            self._results = []
            threads = [t for _, _, t in self._threads]
        end = time.monotonic() + timeout
        for thread in threads:
            thread.join(max(0.0, end - time.monotonic()))
        return not any(t.is_alive() for t in threads)
