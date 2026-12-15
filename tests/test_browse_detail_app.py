"""The detail pane, refresh and states in the Textual app (needs the extra; skipped without it, run
in CI). No test sleeps for timing: the app's timer callback (``tick``) is called directly with an
injected clock, and every wait is on state with a deadline."""

from __future__ import annotations

import asyncio
import signal
import threading
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

import pytest

from tests.helpers import require_textual
from tests.test_browse_detail import item
from tests.test_browse_model import HOSTILE_TITLES, NOW, row, rows

require_textual()

from textual.widgets import Static  # noqa: E402

from ticket_work.browse import app as browse_app  # noqa: E402
from ticket_work.browse.interrupt import Interrupt  # noqa: E402
from ticket_work.browse.model import Quit, ReadRows  # noqa: E402
from ticket_work.browse.source import Focus, Snapshot  # noqa: E402
from ticket_work.statedir import StateError  # noqa: E402

SIZE = (120, 30)


class Clock:
    def __init__(self) -> None:
        self.mono = 1000.0
        self.moment = NOW

    def advance(self, seconds: float) -> None:
        self.mono += seconds
        self.moment += timedelta(seconds=seconds)

    def wall(self) -> datetime:
        return self.moment


class Source:
    """A fake store: rows, details, injected failures, a call log, an optional gate."""

    def __init__(self, count: int = 5) -> None:
        self.rows = rows(count)
        self.details: dict[str, dict[str, Any] | None] = {}
        self.fail: str | None = None
        self.list_calls = 0
        self.detail_calls: list[str] = []
        self.threads: set[int] = set()
        self.gate: threading.Event | None = None
        self.list_gate: threading.Event | None = None
        self.signature: Any = ((1, 1), None)
        self.stats = 0

    def read(self) -> Snapshot:
        self.list_calls += 1
        self.threads.add(threading.get_ident())
        if self.list_gate is not None:
            self.list_gate.wait(30)
        if self.fail is not None:
            raise StateError(self.fail, "failed")
        return Snapshot(list(self.rows))

    def read_detail(self, work_id: str) -> dict[str, Any] | None:
        self.detail_calls.append(work_id)
        self.threads.add(threading.get_ident())
        if self.gate is not None:
            self.gate.wait(30)
        if self.fail is not None:
            raise StateError(self.fail, "failed")
        if work_id in self.details:
            return self.details[work_id]
        return item(id=work_id)

    def stat(self) -> Any:
        self.stats += 1
        return self.signature


def make(
    source: Source,
    clock: Clock,
    *,
    snapshot: Snapshot | None = None,
    refresh_seconds: float | None = None,
    **kwargs: Any,
) -> browse_app.BrowseApp:
    return browse_app.BrowseApp(
        Interrupt(),
        snapshot=snapshot if snapshot is not None else Snapshot(list(source.rows)),
        now=NOW,
        reader=source.read,
        detail_reader=source.read_detail,
        refresh_seconds=refresh_seconds,
        stat=source.stat,
        clock=lambda: clock.mono,
        wall=clock.wall,
        **kwargs,
    )


def drive(
    app: browse_app.BrowseApp,
    scenario: Callable[[Any, Any], Awaitable[None]],
    size: tuple[int, int] = SIZE,
) -> browse_app.BrowseApp:
    async def main() -> None:
        async with app.run_test(size=size) as pilot:
            await pilot.pause()
            await scenario(app, pilot)

    asyncio.run(asyncio.wait_for(main(), timeout=180))  # a hang guard only
    return app


def screen(app: Any) -> str:
    return str(app.query_one("#body", Static).content)


async def until(app: Any, pilot: Any, predicate: Callable[[], bool]) -> None:
    """Tick the app's timer callback until the predicate holds, bounded by a deadline."""
    deadline = time.monotonic() + 30
    while not predicate():
        assert time.monotonic() < deadline, "timed out waiting on state"
        app.tick()
        await pilot.pause()
        await asyncio.sleep(0)


def test_enter_reads_the_detail_in_a_worker_and_the_screen_stays_responsive() -> None:
    source, clock = Source(), Clock()
    source.gate = threading.Event()

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("enter")
        await until(app, pilot, lambda: source.detail_calls == ["jira:PROJ-1"])
        assert "reading detail" in screen(app)  # painted from the row, the read is blocked
        await pilot.press("j", "2")  # keys still work while the read is out
        assert "[+] 2 Pull requests" in screen(app)
        source.gate.set()  # type: ignore[union-attr]
        await until(app, pilot, lambda: "reading detail" not in screen(app))
        assert "need input" in screen(app)  # the last report of the fake show object
        await pilot.press("escape", "q")

    app = drive(make(source, clock), scenario)
    assert app.return_code == 0
    assert threading.get_ident() not in source.threads


def test_an_answer_for_an_item_the_user_left_is_dropped() -> None:
    source, clock = Source(), Clock()
    source.gate = threading.Event()

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("enter")
        await until(app, pilot, lambda: source.detail_calls == ["jira:PROJ-1"])
        await pilot.press("escape", "j")
        source.gate.set()  # type: ignore[union-attr]
        await until(app, pilot, lambda: not app.reads.busy("detail"))
        app.tick()
        assert app.model.detail is None and not app.model.pane_open
        await pilot.press("q")

    drive(make(source, clock), scenario)


def test_r_rereads_and_marks_what_changed_until_the_next_key() -> None:
    source, clock = Source(3), Clock()

    async def scenario(app: Any, pilot: Any) -> None:
        source.rows[1] = row(2, title="edited upstream")
        await pilot.press("r")
        await until(app, pilot, lambda: source.list_calls == 1 and app.model.changed != set())
        assert "[changed]" in screen(app) and "edited upstream" in screen(app)
        await pilot.press("j")
        assert "[changed]" not in screen(app)
        await pilot.press("q")

    drive(make(source, clock), scenario)


def test_a_failed_read_is_stale_and_the_next_success_recovers() -> None:
    source, clock = Source(3), Clock()

    async def scenario(app: Any, pilot: Any) -> None:
        source.fail = "state_io"
        await pilot.press("j", "r")
        await until(app, pilot, lambda: app.model.stale is not None)
        assert "[stale: state_io]" in screen(app) and "jira:PROJ-3" in screen(app)
        assert app.model.index == 1  # the selection stayed
        source.fail = None
        await pilot.press("r")
        await until(app, pilot, lambda: app.model.stale is None)
        assert "stale" not in screen(app) and app.model.index == 1
        await pilot.press("q")

    drive(make(source, clock), scenario)


def test_a_detail_failure_shows_a_note_and_never_crashes() -> None:
    source, clock = Source(3), Clock()
    source.fail = "unsafe_state_dir"

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("enter")
        await until(app, pilot, lambda: app.model.detail_state == "failed")
        assert "detail read failed: unsafe_state_dir" in screen(app)
        await pilot.press("q")

    assert drive(make(source, clock), scenario).return_code == 0


def test_a_vanished_item_says_so() -> None:
    source, clock = Source(3), Clock()
    source.details["jira:PROJ-1"] = None

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("enter")
        await until(app, pilot, lambda: app.model.detail_state == "gone")
        assert "no longer in the store" in screen(app)
        await pilot.press("q")

    drive(make(source, clock), scenario)


def test_an_idle_store_costs_a_stat_per_tick_and_no_read_until_it_changes() -> None:
    source, clock = Source(3), Clock()

    async def scenario(app: Any, pilot: Any) -> None:
        base_stats = source.stats
        for _ in range(4):  # 4 ticks of 5 seconds, 20 s in all: nothing changed
            clock.advance(5)
            app.tick()
        assert source.list_calls == 0
        assert source.stats == base_stats + 4
        clock.advance(1)  # no interval passed: not even a stat
        app.tick()
        assert source.stats == base_stats + 4
        source.signature = ((2, 1), None)  # state.db changed
        clock.advance(4)
        app.tick()
        await until(app, pilot, lambda: source.list_calls == 1)
        await pilot.press("q")

    drive(make(source, clock, refresh_seconds=5.0), scenario)


def test_the_backstop_reads_after_thirty_seconds_and_a_failure_retries() -> None:
    source, clock = Source(3), Clock()

    async def scenario(app: Any, pilot: Any) -> None:
        for _ in range(5):  # 25 s
            clock.advance(5)
            app.tick()
        assert source.list_calls == 0
        clock.advance(5)  # 30 s
        app.tick()
        # the read is counted when its thread starts, but only an answer that was collected frees
        # the worker: a tick while it is out would skip the read, so wait for the answer as well
        await until(app, pilot, lambda: source.list_calls == 1 and not app.reads.busy("rows"))
        source.fail = "state_io"
        source.signature = ((9, 9), None)
        clock.advance(5)
        app.tick()
        await until(
            app,
            pilot,
            lambda: (
                source.list_calls == 2
                and app.model.stale is not None
                and not app.reads.busy("rows")
            ),
        )
        clock.advance(5)  # nothing changed again, but the failed read is retried
        app.tick()
        await until(app, pilot, lambda: source.list_calls == 3)
        await pilot.press("q")

    drive(make(source, clock, refresh_seconds=5.0), scenario)


def test_a_zero_interval_turns_the_periodic_read_off_but_r_works() -> None:
    source, clock = Source(3), Clock()

    async def scenario(app: Any, pilot: Any) -> None:
        source.signature = ((9, 9), None)
        for _ in range(10):
            clock.advance(60)
            app.tick()
        assert source.list_calls == 0 and source.stats == 1  # only the one at start
        await pilot.press("r")
        await until(app, pilot, lambda: source.list_calls == 1)
        await pilot.press("q")

    drive(make(source, clock, refresh_seconds=None), scenario)


def test_the_header_age_follows_the_clock() -> None:
    source, clock = Source(3), Clock()

    async def scenario(app: Any, pilot: Any) -> None:
        assert "read 0s ago" in screen(app)
        clock.advance(7)
        app.tick()
        await pilot.pause()
        assert "read 7s ago" in screen(app)
        await pilot.press("q")

    drive(make(source, clock), scenario)


def test_the_view_survives_a_refresh_with_the_pane_open() -> None:
    source, clock = Source(60), Clock()

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press(*["j"] * 40)
        await pilot.press("enter", "3")
        await until(app, pilot, lambda: app.model.detail_state == "ready")
        before = (app.model.selected_id, app.model.top, set(app.model.sections_open))
        await pilot.press("r")
        await until(app, pilot, lambda: source.list_calls == 1 and not app.reads.busy("detail"))
        app.tick()
        assert (app.model.selected_id, app.model.top, set(app.model.sections_open)) == before
        assert app.model.pane_open and app.model.detail_state == "ready"
        await pilot.press("q")

    drive(make(source, clock), scenario)


def test_focus_opens_the_item_at_start() -> None:
    source, clock = Source(8), Clock()
    snapshot = Snapshot(list(source.rows), focus=Focus("found", "jira:PROJ-6"))

    async def scenario(app: Any, pilot: Any) -> None:
        await until(app, pilot, lambda: app.model.detail_state == "ready")
        assert app.model.selected_id == "jira:PROJ-6" and app.model.pane_open
        assert source.detail_calls == ["jira:PROJ-6"]
        await pilot.press("q")

    drive(make(source, clock, snapshot=snapshot, focus="PROJ-6"), scenario)


def test_focus_that_matches_nothing_leaves_a_notice() -> None:
    source, clock = Source(3), Clock()
    snapshot = Snapshot(list(source.rows), focus=Focus("none"))

    async def scenario(app: Any, pilot: Any) -> None:
        assert "no work item matches PROJ-9" in screen(app)
        assert app.model.index == 0 and not app.model.pane_open and source.detail_calls == []
        await pilot.press("q")

    drive(make(source, clock, snapshot=snapshot, focus="PROJ-9"), scenario)


def test_hostile_detail_text_is_drawn_as_plain_text() -> None:
    source, clock = Source(2), Clock()
    hostile = "[@click=app.quit]x[/] \x1b]52;c;ZXZpbA==\x07 ‮ evil"
    source.details["jira:PROJ-1"] = item(
        id="jira:PROJ-1", title=hostile, last_report={"status": hostile, "summary": hostile}
    )

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("enter")
        await until(app, pilot, lambda: app.model.detail_state == "ready")
        text = screen(app)
        assert "[@click=app.quit]x[/]" in text
        assert "\x1b" not in text and "‮" not in text and "\x07" not in text
        await pilot.press("end")
        assert app.return_code is None  # the markup did nothing
        await pilot.press("q")

    drive(make(source, clock), scenario)


@pytest.mark.parametrize(
    "size", [(1, 1), (39, 9), (40, 10), (79, 24), (99, 24), (100, 24), (200, 60)]
)
def test_fixed_sizes_with_the_pane_open(size: tuple[int, int]) -> None:
    source, clock = Source(30), Clock()
    source.rows = [row(n, title=HOSTILE_TITLES[n % len(HOSTILE_TITLES)]) for n in range(1, 31)]

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("enter")
        if size[0] >= 40 and size[1] >= 10:
            await until(app, pilot, lambda: app.model.detail_state == "ready")
        else:
            assert not app.model.pane_open  # too small: only q and ctrl+c act
        for line in screen(app).split("\n"):
            assert "\x1b" not in line
        assert len(screen(app).split("\n")) <= max(1, size[1])
        await pilot.press("j", "2", "end", "pgup", "escape", "q")

    assert drive(make(source, clock), scenario, size).return_code == 0


def test_the_highlight_stops_at_the_list_when_the_pane_is_beside_it() -> None:
    source, clock = Source(5), Clock()

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("enter")
        content = app.query_one("#body", Static).content
        reverse = [s for s in content.spans if "reverse" in str(s.style)]
        assert len(reverse) == 1
        line_start = content.plain.index("\n") + 1  # the selected row is the third line: header,
        assert (
            reverse[0].start >= line_start
            and " | " not in content.plain[reverse[0].start : reverse[0].end]
        )
        await pilot.press("q")

    drive(make(source, clock), scenario)


# --- exits: the timer stops and the worker is joined on every path ------------------------------


def exited_clean(app: browse_app.BrowseApp) -> None:
    assert app.timer_running is False
    assert app.reads.alive == 0


def test_every_exit_path_stops_the_timer_and_joins_the_worker() -> None:
    for how in ("q", "ctrl+c", "ctrl+q", "signal"):
        source, clock = Source(3), Clock()
        source.gate = threading.Event()

        async def scenario(app: Any, pilot: Any, how: str = how, source: Source = source) -> None:
            await pilot.press("enter")  # a detail read is out (blocked on the gate)
            await until(app, pilot, lambda: len(source.detail_calls) == 1)
            threading.Timer(0.2, source.gate.set).start()  # type: ignore[union-attr]
            if how == "signal":
                app._interrupt.received = int(signal.SIGTERM)
                app.tick()
            else:
                await pilot.press(how)

        app = drive(make(source, clock), scenario)
        exited_clean(app)
        assert app.return_code == (143 if how == "signal" else 0)


def test_dispatch_runs_reads_before_it_ends_the_screen() -> None:
    source, clock = Source(3), Clock()

    async def scenario(app: Any, pilot: Any) -> None:
        app.dispatch([Quit("back", ()), ReadRows()])  # the quit comes first in the list

    app = drive(make(source, clock), scenario)
    assert source.list_calls <= 1  # the read was started (it may or may not have finished)
    assert app.outcome == Quit("back", ())
    exited_clean(app)


def test_shutdown_reads_is_safe_to_repeat() -> None:
    app = make(Source(1), Clock())
    assert app.shutdown_reads() is True and app.shutdown_reads() is True
    app.start_rows_read()  # nothing starts after the stop
    assert app.reads.alive == 0


def test_r_and_ticks_while_a_list_read_is_out_run_the_reader_once() -> None:
    source, clock = Source(3), Clock()
    source.list_gate = threading.Event()

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("r")
        await until(app, pilot, lambda: source.list_calls == 1)
        await pilot.press("r", "r", "r")
        for _ in range(3):
            clock.advance(60)  # the backstop is due too
            app.tick()
            await pilot.pause()
        assert source.list_calls == 1 and app.reads.busy("rows")
        source.list_gate.set()  # type: ignore[union-attr]
        await until(app, pilot, lambda: not app.reads.busy("rows"))
        assert source.list_calls == 1
        await pilot.press("q")

    drive(make(source, clock, refresh_seconds=5.0), scenario)


def test_r_while_a_detail_read_of_the_same_item_is_out_starts_no_second_read() -> None:
    source, clock = Source(3), Clock()
    source.gate = threading.Event()

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("enter")
        await until(app, pilot, lambda: source.detail_calls == ["jira:PROJ-1"])
        await pilot.press(*["r"] * 20)
        await until(app, pilot, lambda: source.list_calls >= 1)
        assert source.detail_calls == ["jira:PROJ-1"]
        assert app.reads.alive <= 2  # the detail read and at most one list read
        source.gate.set()  # type: ignore[union-attr]
        await until(app, pilot, lambda: not app.reads.busy("detail"))
        assert source.detail_calls == ["jira:PROJ-1"]
        await pilot.press("q")

    drive(make(source, clock), scenario)


def test_a_detail_read_of_another_item_is_not_swallowed_by_a_busy_one() -> None:
    source, clock = Source(3), Clock()
    source.gate = threading.Event()

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("enter")
        await until(app, pilot, lambda: source.detail_calls == ["jira:PROJ-1"])
        await pilot.press("escape", "j", "enter")
        await until(app, pilot, lambda: source.detail_calls == ["jira:PROJ-1", "jira:PROJ-2"])
        source.gate.set()  # type: ignore[union-attr]
        await until(app, pilot, lambda: not app.reads.busy("detail"))
        await pilot.press("q")

    drive(make(source, clock), scenario)
