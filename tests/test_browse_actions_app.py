"""The captured actions in the Textual app (needs the extra; skipped without it, run in CI). A fake
runner stands in for the child: it records the vector and the standard input it was given, waits on
a gate the test opens and watches the cancel flag. No test sleeps for timing: every wait is on state
with a deadline, and the clock of the 300 ms rule is a fake one."""

from __future__ import annotations

import json
import signal
import threading
from collections.abc import Callable, Sequence
from typing import Any

from tests.helpers import require_textual
from tests.test_browse_actions import LINK_PLAN, PRUNE_PLAN, REF, SYNC_PLAN, done, error
from tests.test_browse_detail_app import Clock, Source, drive, screen, until
from tests.test_browse_model import HOSTILE_TITLES, NOW, row

require_textual()

from ticket_work.browse import actions  # noqa: E402
from ticket_work.browse import app as browse_app  # noqa: E402
from ticket_work.browse.interrupt import Interrupt  # noqa: E402
from ticket_work.browse.source import Snapshot  # noqa: E402

ACTOR = "human:alex"


class FakeRunner:
    """Answers each call with the next scripted outcome; a call can be held at a gate, and one that
    is stopped by the cancel flag says so."""

    def __init__(self, *outcomes: actions.Outcome) -> None:
        self.script = list(outcomes)
        self.calls: list[tuple[list[str], str | None]] = []
        self.gates: dict[int, threading.Event] = {}
        self.started: dict[int, threading.Event] = {}
        self.stopped: list[int] = []
        self.threads: set[int] = set()
        self._lock = threading.Lock()

    def hold(self, call: int) -> threading.Event:
        gate = self.gates.setdefault(call, threading.Event())
        self.started.setdefault(call, threading.Event())
        return gate

    def started_event(self, call: int) -> threading.Event:
        return self.started.setdefault(call, threading.Event())

    def __call__(
        self, args: Sequence[str], stdin: str | None, cancelled: Callable[[], bool]
    ) -> actions.Outcome:
        with self._lock:
            number = len(self.calls)
            self.calls.append((list(args), stdin))
            self.threads.add(threading.get_ident())
            outcome = self.script.pop(0) if self.script else done(0, {})
        self.started_event(number).set()
        gate = self.gates.get(number)
        if gate is not None:
            while not gate.wait(0.01):
                if cancelled():
                    self.stopped.append(number)
                    return actions.Outcome(None, "", "", cancelled=True)
        return outcome


def make(
    source: Source, clock: Clock, runner: FakeRunner | None, **kwargs: Any
) -> browse_app.BrowseApp:
    return browse_app.BrowseApp(
        Interrupt(),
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
        **kwargs,
    )


def test_prune_dry_runs_then_asks_then_writes_and_rereads_the_list() -> None:
    source, clock = Source(2), Clock()
    runner = FakeRunner(done(0, PRUNE_PLAN), done(0, {"dry_run": False}))
    write_gate = runner.hold(1)

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("P")
        await until(
            app, pilot, lambda: app.model.dialog is not None and app.model.dialog.kind == "confirm"
        )
        text = screen(app)
        assert "would delete 1 work item" in text and "y runs it" in text
        assert "--dry-run" in runner.calls[0][0] and "--item=jira:PROJ-1" in runner.calls[0][0]
        await pilot.press("y")  # the clock has not moved: too soon
        assert len(runner.calls) == 1 and "too soon" in screen(app)
        clock.advance(1.0)
        await pilot.press("y")
        await until(app, pilot, lambda: runner.started_event(1).is_set())
        assert "--dry-run" not in runner.calls[1][0] and "--yes" not in runner.calls[1][0]
        assert app.model.writing is not None
        reads = source.list_calls
        await pilot.press("q", "ctrl+q", "ctrl+c")  # a write is running: no quit
        assert app.return_code is None and "write is running" in screen(app)
        write_gate.set()
        await until(app, pilot, lambda: app.model.writing is None)
        await until(app, pilot, lambda: source.list_calls > reads)  # the list was read again
        assert "pruned" in screen(app)
        await pilot.press("q")

    app = drive(make(source, clock, runner), scenario)
    assert app.return_code == 0
    assert all(f"--actor={ACTOR}" in args for args, _ in runner.calls)
    assert threading.get_ident() not in runner.threads  # never on the screen's thread


def test_a_refusal_shows_the_commands_reason_and_offers_no_y() -> None:
    source, clock = Source(1), Clock()
    runner = FakeRunner(done(20, error("not_active", "the item is not finished")))

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("P")
        await until(
            app, pilot, lambda: app.model.dialog is not None and app.model.dialog.kind == "refused"
        )
        text = screen(app)
        assert "not_active" in text and "not finished" in text and "y runs" not in text
        clock.advance(5.0)
        await pilot.press("y")
        assert len(runner.calls) == 1
        await pilot.press("escape", "q")

    drive(make(source, clock, runner), scenario)


def test_l_types_a_reference_and_runs_a_dry_run_with_it() -> None:
    source, clock = Source(1), Clock()
    runner = FakeRunner(done(0, LINK_PLAN))

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("l", *"https://git.example.com/group/proj/pull/12", "enter")
        await until(
            app, pilot, lambda: app.model.dialog is not None and app.model.dialog.kind == "confirm"
        )
        args = runner.calls[0][0]
        assert args[-3:] == ["--", "jira:PROJ-1", REF] and "--dry-run" in args
        assert "forgectl" in screen(app)
        await pilot.press("escape", "q")

    drive(make(source, clock, runner), scenario)
    assert len(runner.calls) == 1  # the plan was never confirmed: nothing was written


def test_U_sends_the_answer_on_stdin_and_never_in_the_vector() -> None:
    source, clock = Source(1), Clock()
    runner = FakeRunner(done(0, {"dry_run": False}))

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("U", *"take plan b", "enter")
        assert app.model.dialog.kind == "confirm" and runner.calls == []  # no dry run
        clock.advance(1.0)
        await pilot.press("y")
        await until(app, pilot, lambda: app.model.writing is None and bool(runner.calls))
        await pilot.press("q")

    drive(make(source, clock, runner), scenario)
    ((args, stdin),) = runner.calls
    assert stdin == "take plan b" and "take plan b" not in " ".join(args)
    assert "--prompt-file=-" in args and "--dry-run" not in args


def test_d_previews_without_a_write_and_can_be_left_by_quitting() -> None:
    source, clock = Source(1), Clock()
    runner = FakeRunner(done(0, SYNC_PLAN))

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("d")
        await until(
            app, pilot, lambda: app.model.dialog is not None and app.model.dialog.kind == "info"
        )
        assert "pr_opened" in screen(app)
        await pilot.press("escape", "q")

    app = drive(make(source, clock, runner), scenario)
    assert app.return_code == 0 and "--dry-run" in runner.calls[0][0]


def test_quitting_stops_a_dry_run_that_is_still_out() -> None:
    source, clock = Source(1), Clock()
    runner = FakeRunner()
    runner.hold(0)  # never released: only the cancel flag ends it

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("d")
        await until(app, pilot, lambda: runner.started_event(0).is_set())
        await pilot.press("ctrl+q")

    app = drive(make(source, clock, runner), scenario)
    assert app.return_code == 0
    assert (
        runner.stopped == [0] and app.reads.alive == 0
    )  # the child was stopped, the thread joined


def test_escape_during_a_dry_run_stops_the_child() -> None:
    source, clock = Source(1), Clock()
    runner = FakeRunner()
    runner.hold(0)  # never released: only the cancel flag ends it

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("d")
        await until(app, pilot, lambda: runner.started_event(0).is_set())
        await pilot.press("escape")
        await until(app, pilot, lambda: runner.stopped == [0])
        assert app.model.dialog is None
        await pilot.press("q")

    app = drive(make(source, clock, runner), scenario)
    assert app.return_code == 0 and runner.stopped == [0]


def test_a_write_that_ends_while_a_list_read_is_in_flight_reads_the_list_again() -> None:
    source, clock = Source(1), Clock()
    runner = FakeRunner(done(0, PRUNE_PLAN), done(0, {"dry_run": False}))
    gate = threading.Event()
    source.list_gate = gate

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("r")  # a list read is out and held at its gate
        await until(app, pilot, lambda: source.list_calls == 1)
        await pilot.press("P")
        await until(
            app, pilot, lambda: app.model.dialog is not None and app.model.dialog.kind == "confirm"
        )
        clock.advance(1.0)
        await pilot.press("y")
        await until(app, pilot, lambda: app.model.writing is None)  # the write ended
        assert source.list_calls == 1  # the read in flight was not joined by a second one
        gate.set()
        await until(app, pilot, lambda: source.list_calls == 2)  # the list is read again after it
        await pilot.press("q")

    drive(make(source, clock, runner), scenario)


def test_a_signal_stops_a_running_write_and_ends_the_screen() -> None:
    source, clock = Source(1), Clock()
    runner = FakeRunner(done(0, PRUNE_PLAN))
    runner.hold(1)

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("P")
        await until(
            app, pilot, lambda: app.model.dialog is not None and app.model.dialog.kind == "confirm"
        )
        clock.advance(1.0)
        await pilot.press("y")
        await until(app, pilot, lambda: runner.started_event(1).is_set())
        app._interrupt.received = int(signal.SIGTERM)
        app.tick()

    app = drive(make(source, clock, runner), scenario)
    assert app.return_code == 143 and runner.stopped == [1]


def test_without_a_runner_no_action_starts() -> None:
    source, clock = Source(1), Clock()

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("P", "l", "d", "U", "L")
        assert app.model.dialog is None
        await pilot.press("q")

    drive(make(source, clock, None), scenario)


def test_a_runner_that_raises_is_a_refusal_not_a_crash() -> None:
    source, clock = Source(1), Clock()

    def broken(
        args: Sequence[str], stdin: str | None, cancelled: Callable[[], bool]
    ) -> actions.Outcome:
        raise RuntimeError("boom")

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("P")
        await until(
            app, pilot, lambda: app.model.dialog is not None and app.model.dialog.kind == "refused"
        )
        assert "could not be started" in screen(app) and "boom" not in screen(app)
        await pilot.press("escape", "q")

    app = drive(make(source, clock, broken), scenario)  # type: ignore[arg-type]
    assert app.return_code == 0


def hostile_session(title: str) -> FakeRunner:
    source, clock = Source(1), Clock()
    source.rows = [row(1, title=title, phase="merged")]
    runner = FakeRunner(done(0, PRUNE_PLAN), done(0, {}))

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("P")
        await until(
            app, pilot, lambda: app.model.dialog is not None and app.model.dialog.kind == "confirm"
        )
        text = screen(app)
        assert "\x1b" not in text and "\x07" not in text
        clock.advance(1.0)
        await pilot.press("y")
        await until(app, pilot, lambda: app.model.writing is None and len(runner.calls) == 2)
        await pilot.press("q")

    drive(make(source, clock, runner), scenario)
    return runner


def test_hostile_title_never_in_argv_or_stdin() -> None:
    for title in HOSTILE_TITLES:
        runner = hostile_session(title)
        for args, stdin in runner.calls:
            joined = json.dumps([*args, stdin], ensure_ascii=False)
            if title.strip():
                assert title not in joined
            assert "[@click" not in joined
            assert stdin is None  # prune sends nothing on standard input
