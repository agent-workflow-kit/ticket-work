"""The query panel, the ``/`` filter and the retention toggle in the Textual app (needs the extra;
skipped without it, run in CI). No test sleeps for timing: the app's timer callback is called
directly and every wait is on state with a deadline."""

from __future__ import annotations

import threading
from typing import Any

from tests.helpers import require_textual
from tests.test_browse_detail_app import Clock, drive, screen, until
from tests.test_browse_model import NOW, row

require_textual()

from textual import events  # noqa: E402

from ticket_work import query  # noqa: E402
from ticket_work.browse import app as browse_app  # noqa: E402
from ticket_work.browse.interrupt import Interrupt  # noqa: E402
from ticket_work.browse.source import Settings, Snapshot  # noqa: E402


class Store:
    """A fake store of two sets of rows (the age rule hides the finished ones unless told not to),
    with the settings the way ``screen.run`` wires them."""

    def __init__(self) -> None:
        self.recent = [
            row(1, title="alpha parser", phase="working"),
            row(2, title="beta parser", phase="in_review"),
            row(3, title="gamma", phase="working"),
        ]
        self.finished = [row(4, title="old delta", phase="merged")]
        self.settings = Settings()
        self.calls: list[bool] = []  # the retention each read was made with
        self.gate: threading.Event | None = None
        self.second_gate: threading.Event | None = None  # holds every read after the first
        self.started = threading.Event()

    def read(self) -> Snapshot:
        wanted = self.settings.all_items
        self.calls.append(wanted)
        self.started.set()
        gate = self.gate if len(self.calls) == 1 else self.second_gate
        if gate is not None:
            gate.wait(30)
        universe = [*self.recent, *(self.finished if wanted else [])]
        return Snapshot(universe, universe=universe, aged_out=0 if wanted else len(self.finished))

    def snapshot(self) -> Snapshot:
        universe = list(self.recent)
        return Snapshot(universe, universe=universe, aged_out=len(self.finished))


def make(store: Store, **kwargs: Any) -> browse_app.BrowseApp:
    clock = Clock()
    return browse_app.BrowseApp(
        Interrupt(),
        snapshot=store.snapshot(),
        settings=store.settings,
        now=NOW,
        reader=store.read,
        refresh_seconds=None,
        clock=lambda: clock.mono,
        wall=clock.wall,
        **kwargs,
    )


def test_a_query_typed_in_the_panel_applies_without_any_read() -> None:
    store = Store()

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("F")
        assert "Query" in screen(app) and "3 items" in screen(app)
        await pilot.press(*"phase = 'working'")
        assert "2 of 3 items match; 0 undecided" in screen(app)
        await pilot.press("enter")
        assert [r["key"] for r in app.model.rows] == ["PROJ-1", "PROJ-3"]
        assert "[query]" in screen(app) and "query applied: 2 items" in screen(app)
        await pilot.press("q")

    app = drive(make(store), scenario)
    assert store.calls == [] and app.return_code == 0  # not one read


def test_an_error_shows_the_position_and_keeps_the_list() -> None:
    store = Store()

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("F", *"phase =", "enter")
        assert app.model.panel is not None
        text = screen(app)
        assert "error:" in text and "at position 7" in text and "^" in text
        assert len(app.model.rows) == 3 and app.model.parsed is None
        await pilot.press("escape", "q")

    drive(make(store), scenario)


def test_keys_of_the_line_reach_the_panel_through_textual() -> None:
    """tab, backspace, ctrl+u, up and down are Textual key names that must arrive unchanged."""
    store = Store()

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("F", *"abc", "backspace")
        assert app.model.panel.line.text == "ab"
        await pilot.press("ctrl+u")
        assert app.model.panel.line.text == ""
        await pilot.press("tab", "1")
        assert app.model.panel.line.text == "needs_attention" and app.model.panel.focus == "presets"
        await pilot.press("tab", *"x")
        assert app.model.panel.line.text == "needs_attentionx"
        await pilot.press("escape", "q")

    drive(make(store), scenario)


def test_a_bracketed_paste_is_plain_text_with_controls_dropped() -> None:
    store = Store()

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("F")
        app.post_message(events.Paste("phase\x1b[2J = 'merged'\n\x07"))
        await pilot.pause()
        assert app.model.panel.line.text == "phase[2J = 'merged'"
        await pilot.press("escape")
        app.post_message(events.Paste("ignored"))  # nothing is open
        await pilot.pause()
        assert app.model.panel is None and app.model.text_filter == ""
        await pilot.press("q")

    drive(make(store), scenario)


def test_markup_typed_into_the_line_and_the_filter_is_drawn_as_text() -> None:
    store = Store()

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("F", *"[@click=app.quit]x[/]")
        await pilot.pause()
        assert "[@click=app.quit]x[/]" in screen(app)
        await pilot.click("#body")
        await pilot.press("escape", "/", *"[bold]")
        await pilot.pause()
        assert app.is_running and "/[bold]_" in screen(app)
        await pilot.press("escape", "q")

    assert drive(make(store), scenario).return_code == 0


def test_the_filter_narrows_in_memory_and_escape_restores() -> None:
    store = Store()

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("/", *"parser", "enter")
        assert [r["key"] for r in app.model.rows] == ["PROJ-1", "PROJ-2"]
        assert "[filter: parser]" in screen(app)
        await pilot.press("escape")
        assert len(app.model.rows) == 3
        await pilot.press("q")

    drive(make(store), scenario)
    assert store.calls == []


def test_a_reads_universe_is_filtered_with_the_current_query_and_filter() -> None:
    store = Store()

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("F", *"phase = 'working'", "enter", "/", *"gamma", "enter")
        store.recent.append(row(9, title="gamma two", phase="working"))
        await pilot.press("r")
        await until(app, pilot, lambda: len(store.calls) == 1 and not app.reads.busy("rows"))
        await until(app, pilot, lambda: len(app.model.rows) == 2)
        assert [r["key"] for r in app.model.rows] == ["PROJ-3", "PROJ-9"]
        await pilot.press("q")

    drive(make(store), scenario)


def test_a_lifts_the_retention_rule_with_a_read_and_a_restores_it() -> None:
    store = Store()

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("a")
        await until(app, pilot, lambda: "PROJ-4" in [r["key"] for r in app.model.rows])
        assert store.calls == [True] and "[all items]" in screen(app)
        await pilot.press("a")
        await until(app, pilot, lambda: len(app.model.rows) == 3)
        assert store.calls == [True, False] and "[all items]" not in screen(app)
        await pilot.press("q")

    drive(make(store), scenario)


def test_a_pressed_while_a_read_is_out_is_read_again_and_the_old_answer_is_dropped() -> None:
    store = Store()
    store.gate = threading.Event()
    store.second_gate = threading.Event()

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("r")  # a read with the age rule on, held at the first gate
        await until(app, pilot, store.started.is_set)
        await pilot.press("a")  # asked for while that one is out
        assert store.calls == [False]
        store.recent.append(row(7, title="added meanwhile", phase="working"))
        store.gate.set()  # type: ignore[union-attr]
        # the second read (all items) starts only after the first answer was collected, so the
        # first answer has been seen and dropped by now: it must not have reached the screen
        await until(app, pilot, lambda: store.calls == [False, True])
        assert "PROJ-7" not in [r["key"] for r in app.model.rows]
        assert app.model.all_items
        store.second_gate.set()  # type: ignore[union-attr]
        await until(app, pilot, lambda: "PROJ-7" in [r["key"] for r in app.model.rows])
        assert "[all items]" in screen(app)
        assert {"PROJ-4", "PROJ-7"} <= {r["key"] for r in app.model.rows}
        await pilot.press("q")

    drive(make(store), scenario)


def test_the_reader_sees_the_toggle_set_on_the_screens_thread_before_it_starts() -> None:
    store = Store()

    async def scenario(app: Any, pilot: Any) -> None:
        assert store.settings.all_items is False
        await pilot.press("a")
        assert store.settings.all_items is True  # set before the worker could run
        await until(app, pilot, lambda: store.calls == [True])
        await pilot.press("q")

    drive(make(store), scenario)


def test_a_costly_query_in_a_new_read_leaves_the_rows_and_marks_them_stale() -> None:
    store = Store()
    heavy = " OR ".join(["title LIKE '%aaaaaaaab'"] * 37)

    async def scenario(app: Any, pilot: Any) -> None:
        store.recent.append(row(8, title="a" * 600))
        app.model.parsed = query.parse(heavy)
        before = list(app.model.rows)
        await pilot.press("r")
        await until(app, pilot, lambda: app.model.stale is not None)
        assert app.model.stale[0] == "too_expensive" and app.model.rows == before
        assert "[stale: too_expensive]" in screen(app)
        await pilot.press("q")

    drive(make(store), scenario)


def test_two_a_presses_while_a_read_is_out_leave_no_redundant_read() -> None:
    store = Store()
    store.gate = threading.Event()

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("r")  # a read with the age rule on, held at the gate
        await until(app, pilot, store.started.is_set)
        await pilot.press("a")  # the read in flight is for the other setting
        assert app._reread
        await pilot.press("a")  # back to the setting the read in flight answers for
        assert not app._reread
        store.gate.set()  # type: ignore[union-attr]
        await until(app, pilot, lambda: not app.reads.busy("rows"))
        app.tick()
        assert store.calls == [False] and not app._reread
        await pilot.press("q")

    drive(make(store), scenario)
