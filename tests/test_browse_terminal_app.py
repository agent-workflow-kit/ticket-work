"""The terminal children in the Textual app (needs the extra; skipped without it, run in CI). A fake
terminal runner stands in for the gateway: it records the vector, the label, the notice and whether
the screen was suspended and the SIGINT handler swapped when it was called. The headless driver
cannot suspend, so the tests that need a suspend replace it with a recording context manager; one
test leaves it alone and sees ``SuspendNotSupported``. The real suspend, the process group and the
terminal are covered by the pty tests."""

from __future__ import annotations

import contextlib
import signal
import threading
from collections.abc import Callable, Iterator, Sequence
from typing import Any

import pytest

from tests.helpers import require_textual
from tests.test_browse_actions import PRUNE_PLAN, done
from tests.test_browse_actions_app import FakeRunner
from tests.test_browse_detail_app import Clock, Source, drive, screen, until
from tests.test_browse_model import NOW

require_textual()

from ticket_work.browse import actions  # noqa: E402
from ticket_work.browse import app as browse_app  # noqa: E402
from ticket_work.browse.actions import TerminalOutcome  # noqa: E402
from ticket_work.browse.interrupt import Interrupt  # noqa: E402
from ticket_work.browse.source import Snapshot  # noqa: E402

ACTOR = "human:alex"


class FakeTerminal:
    def __init__(self, *outcomes: TerminalOutcome, interrupt: Interrupt | None = None) -> None:
        self.script = list(outcomes)
        self.calls: list[dict[str, Any]] = []
        self.interrupt = interrupt
        self.suspended = False
        self.events: list[str] = []

    def __call__(
        self,
        args: Sequence[str],
        label: str,
        notice: str,
        pending_signal: Callable[[], int | None],
    ) -> TerminalOutcome:
        self.calls.append(
            {
                "args": list(args),
                "label": label,
                "notice": notice,
                "suspended": self.suspended,
                "sigint": signal.getsignal(signal.SIGINT),
                "thread": threading.current_thread() is threading.main_thread(),
                "pending": pending_signal(),
            }
        )
        self.events.append("run")
        return self.script.pop(0) if self.script else TerminalOutcome(0)


def make(
    source: Source,
    clock: Clock,
    terminal: FakeTerminal | None,
    runner: FakeRunner | None = None,
    interrupt: Interrupt | None = None,
) -> browse_app.BrowseApp:
    app = browse_app.BrowseApp(
        interrupt or Interrupt(),
        snapshot=Snapshot(list(source.rows)),
        now=NOW,
        reader=source.read,
        detail_reader=source.read_detail,
        refresh_seconds=None,
        stat=source.stat,
        clock=lambda: clock.mono,
        wall=clock.wall,
        forward=actions.Forward(actor=ACTOR),
        runner=runner,
        terminal=terminal,
    )
    if terminal is not None:

        @contextlib.contextmanager
        def suspend() -> Iterator[None]:
            terminal.suspended = True
            terminal.events.append("suspend")
            try:
                yield
            finally:
                terminal.suspended = False
                terminal.events.append("resume")

        app.suspend = suspend  # type: ignore[method-assign]
    return app


def test_s_suspends_runs_the_child_resumes_and_reads_the_list_again() -> None:
    source, clock, terminal = Source(2), Clock(), FakeTerminal(TerminalOutcome(3))

    async def scenario(app: Any, pilot: Any) -> None:
        reads = source.list_calls
        await pilot.press("s")
        assert terminal.events == ["suspend", "run", "resume"]
        call = terminal.calls[0]
        assert call["suspended"] is True and call["thread"] is True  # on the screen's own thread
        assert call["args"] == [f"--actor={ACTOR}", "sync", "--", "jira:PROJ-1"]
        assert call["label"] == "sync" and call["notice"].startswith("running `ticket-work ")
        assert app.model.dialog is None  # no dialog of the TUI stands in front of the command
        await until(app, pilot, lambda: source.list_calls > reads)  # the list is read again
        assert "sync jira:PROJ-1 exited 3" in screen(app)
        await pilot.press("q")

    assert drive(make(source, clock, terminal), scenario).return_code == 0


def test_a_sigint_to_the_browse_does_nothing_while_the_child_runs_and_the_handler_returns() -> None:
    source, clock, terminal = Source(1), Clock(), FakeTerminal()

    async def scenario(app: Any, pilot: Any) -> None:
        before = signal.getsignal(signal.SIGINT)  # whatever the running loop installed
        await pilot.press("x")
        during = terminal.calls[0]["sigint"]
        assert callable(during) and during is not signal.SIG_IGN and during != before
        assert signal.getsignal(signal.SIGINT) == before  # back after the child
        await pilot.press("q")

    drive(make(source, clock, terminal), scenario)


def test_each_terminal_key_builds_its_own_vector() -> None:
    source, clock, terminal = Source(1), Clock(), FakeTerminal()
    source.rows[0]["pending"] = ["pd-aaaaaaaa"]

    async def scenario(app: Any, pilot: Any) -> None:
        for key in ("s", "S", "u", "x", "c", "X"):
            await pilot.press(key)
        await pilot.press("q")

    drive(make(source, clock, terminal), scenario)
    words = [(c["args"][1], c["args"][-1]) for c in terminal.calls]
    assert words == [
        ("sync", "jira:PROJ-1"),
        ("start", "jira:PROJ-1"),
        ("resume", "jira:PROJ-1"),
        ("stop", "jira:PROJ-1"),
        ("confirm", "pd-aaaaaaaa"),
        ("reject", "pd-aaaaaaaa"),
    ]
    assert all("--yes" not in c["args"] and "--json" not in c["args"] for c in terminal.calls)


def test_several_records_are_chosen_from_a_picker_before_the_command_runs() -> None:
    source, clock, terminal = Source(1), Clock(), FakeTerminal()
    source.rows[0]["pending"] = ["pd-aaaaaaaa", "pd-bbbbbbbb"]

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("c")
        assert terminal.calls == [] and "choose the pending record" in screen(app)
        await pilot.press("2")
        assert [c["args"][-1] for c in terminal.calls] == ["pd-bbbbbbbb"]
        await pilot.press("q")

    drive(make(source, clock, terminal), scenario)


def test_a_signal_that_ended_the_child_ends_the_screen_with_its_code_and_reads_nothing() -> None:
    source, clock = Source(1), Clock()
    interrupt = Interrupt()
    terminal = FakeTerminal(TerminalOutcome(None, interrupted=signal.SIGTERM), interrupt=interrupt)

    async def scenario(app: Any, pilot: Any) -> None:
        interrupt.received = int(signal.SIGTERM)  # what the handler records while the child runs
        reads = source.list_calls
        await pilot.press("s")
        await until(app, pilot, lambda: app.return_code is not None)
        assert source.list_calls == reads

    app = drive(make(source, clock, terminal, interrupt=interrupt), scenario)
    assert app.return_code == 143


def test_without_a_suspend_nothing_runs_and_the_status_says_so() -> None:
    """The headless driver cannot suspend: ``SuspendNotSupported`` refuses the key (A-4)."""
    source, clock, terminal = Source(1), Clock(), FakeTerminal()
    app = make(source, clock, terminal)
    del app.suspend  # the real one: the headless driver refuses it

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("s")
        assert terminal.calls == []
        assert "cannot suspend the screen; nothing was run" in screen(app)
        await pilot.press("q")

    assert drive(app, scenario).return_code == 0


def test_no_terminal_runner_means_the_keys_run_nothing() -> None:
    source, clock = Source(1), Clock()
    runner = FakeRunner()

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("s")
        assert "no terminal command can run here" in screen(app) and runner.calls == []
        await pilot.press("q")

    drive(make(source, clock, None, runner), scenario)


def test_a_terminal_child_cannot_start_while_a_captured_write_runs() -> None:
    source, clock, terminal = Source(1), Clock(), FakeTerminal()
    runner = FakeRunner(done(0, PRUNE_PLAN), done(0, {"dry_run": False}))
    gate = runner.hold(1)

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("P")
        await until(
            app, pilot, lambda: app.model.dialog is not None and app.model.dialog.kind == "confirm"
        )
        clock.advance(1.0)
        await pilot.press("y")
        await until(app, pilot, lambda: runner.started_event(1).is_set())
        await pilot.press("s", "S", "u", "x", "c", "X")  # the dialog of the write takes the keys
        assert terminal.calls == []
        gate.set()
        await until(app, pilot, lambda: app.model.writing is None)
        await pilot.press("q")

    drive(make(source, clock, terminal, runner), scenario)


@pytest.mark.parametrize("title", ["[@click=app.quit]x[/]", "\x1b]52;c;ZXZpbA==\x07"])
def test_a_hostile_title_is_not_in_the_vector_the_notice_or_the_status(title: str) -> None:
    source, clock, terminal = Source(1), Clock(), FakeTerminal()
    source.rows[0]["title"] = title

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("s")
        shown = app.model.status  # the row's title is drawn as plain text; the status has none
        assert "\x1b" not in shown and "[@click" not in shown and "52;c" not in shown
        await pilot.press("q")

    drive(make(source, clock, terminal), scenario)
    call = terminal.calls[0]
    assert title not in "".join(call["args"]) and title not in call["notice"]
