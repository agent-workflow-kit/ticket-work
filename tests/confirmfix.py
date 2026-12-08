"""Fixtures of the confirmation tests: a request builder and a pseudo-terminal that a thread
drives like a person."""

from __future__ import annotations

import os
import pty
import select
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from ticket_work.startseams import ConfirmRequest

CHANGES = (
    {"step": "transition", "field": "status", "from": "To Do", "to": "In Progress"},
    {"step": "transition", "field": "assignee", "from": "none", "to": "me"},
    {"step": "sprint_add", "field": "sprint", "from": "none", "to": "Sprint 7"},
)


def request(**over: Any) -> ConfirmRequest:
    """A request for a human at a terminal, a rule that asks and a plan with changes: row 7."""
    base: dict[str, Any] = {
        "work_id": "main:DEMO-2",
        "key": "DEMO-2",
        "title": "Fix the login page",
        "actor": "human:t",
        "human": True,
        "tty": True,
        "yes": False,
        "rule_confirm": "ask",
        "gate_allows": False,
        "empty_plan": False,
        "queue_full": False,
        "repo": "host.example/org/repo",
        "branch": "feat/demo-2-fix-the-login-page",
        "base": "main",
        "mode": "interactive",
        "sandbox": "isolated",
        "setting_sources": ["project"],
        "reporter_account_id": "acct-0001",
        "reporter_display_name": "Ann Example",
        "reporter_trusted": True,
        "changes": CHANGES,
    }
    base.update(over)
    return ConfirmRequest(**base)


@dataclass
class Person:
    """The master side of a pseudo-terminal, driven by a thread: it collects everything the
    program under test writes and, once the text ``wait_for`` has appeared, types the next of
    ``replies`` (a reply is bytes; ``None`` stops answering). ``path`` is the slave's device."""

    master: int
    slave: int
    path: str
    replies: list[bytes | None] = field(default_factory=lambda: [])
    wait_for: bytes = b"[y/N] "
    seen: bytes = b""
    prompts: int = 0
    _stop: threading.Event = field(default_factory=threading.Event)
    _thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        consumed = 0
        while not self._stop.is_set():
            ready, _, _ = select.select([self.master], [], [], 0.05)
            if not ready:
                continue
            try:
                chunk = os.read(self.master, 4096)
            except OSError:
                return
            if not chunk:
                return
            self.seen += chunk
            while self.wait_for in self.seen[consumed:]:
                consumed = self.seen.index(self.wait_for, consumed) + len(self.wait_for)
                self.prompts += 1
                if self.replies:
                    reply = self.replies.pop(0)
                    if reply is not None:
                        os.write(self.master, reply)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(5)

    def text(self) -> str:
        return self.seen.decode("utf-8", "replace")


@contextmanager
def person(replies: list[bytes | None] | None = None) -> Iterator[Person]:
    """A pseudo-terminal whose slave side the program opens by ``path``."""
    master, slave = pty.openpty()
    try:
        who = Person(master, slave, os.ttyname(slave), replies=list(replies or []))
        who.start()
        try:
            yield who
        finally:
            who.stop()
    finally:
        os.close(master)
        os.close(slave)


def wait_until(check: Callable[[], bool], seconds: float = 10) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.02)
    return check()


class Proxy:
    """A module stand-in that answers every name like ``module`` except the ``over`` ones, so a
    test replaces one call inside the code under test without touching the real module (other
    threads, such as the driving person, keep the real one)."""

    def __init__(self, module: Any, **over: Any) -> None:
        self._module = module
        self._over = over

    def __getattr__(self, name: str) -> Any:
        if name in self._over:
            return self._over[name]
        return getattr(self._module, name)
