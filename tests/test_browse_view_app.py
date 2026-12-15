"""The list pane in the Textual app: sizes, hostile text, keys, ``NO_COLOR``, the result and the
timer (needs the extra; skipped without it, run in CI). Waits are on state, never on sleeps."""

from __future__ import annotations

import asyncio
import signal
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from tests.helpers import require_textual
from tests.test_browse_model import HOSTILE_TITLES, NOW, layout_sizes, row

require_textual()

from rich.cells import cell_len  # noqa: E402
from textual.widgets import Static  # noqa: E402

from ticket_work.browse import app as browse_app  # noqa: E402
from ticket_work.browse import cells  # noqa: E402
from ticket_work.browse.interrupt import Interrupt  # noqa: E402
from ticket_work.browse.model import State  # noqa: E402
from ticket_work.sanitize import sanitize_text  # noqa: E402

SIZES = [(1, 1), (39, 9), (40, 10), (79, 24), (99, 24), (100, 24), (200, 60)]


def items(count: int = 30) -> list[dict[str, Any]]:
    return [row(n, title=HOSTILE_TITLES[n % len(HOSTILE_TITLES)]) for n in range(1, count + 1)]


def drive(
    scenario: Callable[[Any, Any], Awaitable[None]],
    *,
    size: tuple[int, int] = (80, 24),
    rows: list[dict[str, Any]] | None = None,
    **kwargs: Any,
) -> Any:
    app = browse_app.BrowseApp(
        Interrupt(), rows=items() if rows is None else rows, now=NOW, **kwargs
    )

    async def main() -> None:
        async with app.run_test(size=size) as pilot:
            await pilot.pause()
            await scenario(app, pilot)

    asyncio.run(asyncio.wait_for(main(), timeout=180))  # a hang guard only
    return app


def screen_text(app: Any) -> str:
    return str(app.query_one("#body", Static).content)


def check_fits(app: Any, size: tuple[int, int]) -> None:
    lines = screen_text(app).split("\n")
    assert len(lines) <= max(1, size[1]), size
    for line in lines:
        assert cell_len(line) <= size[0], (size, line)  # Rich's measure, not only ours
        assert "\x1b" not in line


@pytest.mark.parametrize("size", SIZES)
def test_fixed_sizes_draw_within_the_terminal_and_quit(size: tuple[int, int]) -> None:
    async def scenario(app: Any, pilot: Any) -> None:
        check_fits(app, size)
        await pilot.press("j", "j", "space")
        check_fits(app, size)
        await pilot.press("pagedown", "end", "home")
        check_fits(app, size)
        await pilot.press("q")

    app = drive(scenario, size=size)
    assert app.return_code == 0


def test_a_width_sweep_at_height_24_with_resizes() -> None:
    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("j", "j", "j")
        chosen = app.model.selected_id
        for width in [*range(1, 61), *range(67, 201, 7)]:
            await pilot.resize_terminal(width, 24)
            await pilot.pause()
            check_fits(app, (width, 24))
            assert app.model.selected_id == chosen
            if width >= 40:
                assert sum(1 for x in screen_text(app).split("\n") if x.startswith(">")) == 1
        await pilot.press("q")

    assert drive(scenario).return_code == 0


def test_hostile_text_is_drawn_as_plain_text_and_does_nothing() -> None:
    hostile = "[@click=app.quit]x[/] \x1b]52;c;ZXZpbA==\x07 [bold]y"

    async def scenario(app: Any, pilot: Any) -> None:
        text = screen_text(app)
        assert "[@click=app.quit]x[/]" in text and "<U+001B>" in text and "\x1b" not in text
        await pilot.click("#body", offset=(10, 3))
        await pilot.pause()
        assert app.is_running
        await pilot.press("q")

    drive(scenario, rows=[row(1, title=hostile)], warning=hostile, size=(200, 24))


def test_every_hostile_fixture_at_every_fixed_size() -> None:
    async def scenario(app: Any, pilot: Any) -> None:
        for size in SIZES:
            await pilot.resize_terminal(*size)
            await pilot.pause()
            check_fits(app, size)
        await pilot.press("q")

    assert drive(scenario).return_code == 0


def test_the_selected_row_is_reverse_video_and_nothing_else_is_styled() -> None:
    seen: dict[str, Any] = {}

    async def scenario(app: Any, pilot: Any) -> None:
        content = app.query_one("#body", Static).content
        seen["styles"] = {str(span.style) for span in content.spans} | {str(content.style)}
        await pilot.press("q")

    drive(scenario)
    assert seen["styles"] - {"", "reverse"} == set()
    assert "reverse" in seen["styles"]


def test_no_color_is_honored_and_the_text_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    texts: dict[str, str] = {}

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("space")
        texts[str(app.no_color)] = screen_text(app)
        await pilot.press("q")

    monkeypatch.delenv("NO_COLOR", raising=False)
    drive(scenario)
    monkeypatch.setenv("NO_COLOR", "1")
    drive(scenario)
    assert set(texts) == {"False", "True"}  # Textual turned its own colors off
    assert texts["False"] == texts["True"]  # and the marks are the same words and symbols
    assert ">*" in texts["True"]


def test_keys_move_mark_and_help() -> None:
    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("j", "j")
        assert app.model.index == 2
        await pilot.press("space")
        assert app.model.marks == {"jira:PROJ-3"} and ">*" in screen_text(app)
        await pilot.press("question_mark")
        assert app.model.help_open and "Keys" in screen_text(app)
        await pilot.press("space")
        assert app.model.marks == {"jira:PROJ-3"}  # a list key does nothing in the help
        await pilot.press("escape")
        assert not app.model.help_open
        await pilot.press("s")  # no runner in this app: the key says so and runs nothing
        assert "without a command runner" in screen_text(app)
        await pilot.press("q")

    assert drive(scenario).return_code == 0


def test_ctrl_c_and_ctrl_q_quit_from_the_list_and_from_the_help() -> None:
    for key in ("ctrl+c", "ctrl+q"):

        async def scenario(app: Any, pilot: Any, key: str = key) -> None:
            await pilot.press("question_mark")
            await pilot.press(key)

        assert drive(scenario).return_code == 0


def test_open_ends_with_the_marked_ids_when_a_result_file_was_asked_for() -> None:
    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("space", "j", "j", "space")
        await pilot.press("o")

    app = drive(scenario, has_result_file=True)
    assert app.return_code == 0
    assert app.outcome is not None
    assert (app.outcome.intent, app.outcome.selected) == ("open", ("jira:PROJ-1", "jira:PROJ-3"))


def test_open_without_a_result_file_keeps_running() -> None:
    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("o")
        assert app.is_running and "--result-file" in screen_text(app)
        await pilot.press("q")

    app = drive(scenario)
    assert app.outcome is not None and app.outcome.intent == "back"


def test_a_quit_is_back_with_no_ids() -> None:
    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("space", "q")

    app = drive(scenario, has_result_file=True)
    assert app.outcome is not None
    assert (app.outcome.intent, app.outcome.selected) == ("back", ())


# --- the timer stops on every exit path ----------------------------------------------------------


@pytest.mark.parametrize("path", ["q", "ctrl+c", "o", "signal", "exception"])
def test_the_timer_and_the_workers_stop_on_every_exit_path(path: str) -> None:
    interrupt = Interrupt()
    app = browse_app.BrowseApp(interrupt, rows=items(3), now=NOW, has_result_file=True)

    def fail(key: str, size: tuple[int, int]) -> list[Any]:
        raise RuntimeError("boom in a key handler")

    async def main() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            assert app.timer_running  # running while the screen is up
            if path == "signal":
                interrupt.received = int(signal.SIGTERM)
                app.check_interrupt()
            elif path == "exception":
                app.model.handle = fail  # type: ignore[method-assign]
                await pilot.press("j")
            else:
                await pilot.press(path)
            await pilot.pause()

    if path == "exception":
        with pytest.raises(RuntimeError, match="boom in a key handler"):
            asyncio.run(asyncio.wait_for(main(), timeout=180))
    else:
        asyncio.run(asyncio.wait_for(main(), timeout=180))
    assert not app.timer_running
    assert not [w for w in app.workers if not w.is_finished]


def test_a_tiny_terminal_only_quits_with_q_and_ctrl_c() -> None:
    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("j", "space", "question_mark", "o")
        assert app.is_running and app.model.marks == set() and not app.model.help_open
        assert screen_text(app) == "terminal too small (need 40x10)"  # 31 cells: fits at 39
        await pilot.press("q")

    assert drive(scenario, size=(39, 9), has_result_file=True).return_code == 0


# --- our cell widths against Rich's ------------------------------------------------------------


def test_our_cell_width_never_undercounts_rich_for_any_sanitizer_clean_code_point() -> None:
    """A width below Rich's overflows the terminal line by the difference; a width above it only
    leaves a cell empty. Holds on every Python, since the wide ranges are named in ``cells``."""
    undercount = []
    for code in range(0x30000):
        if 0xD800 <= code <= 0xDFFF:
            continue
        ch = chr(code)
        if sanitize_text(ch, limit=10) != ch:
            continue
        if cells.char_width(ch) < cell_len(ch):
            undercount.append(hex(code))
    assert undercount == []


@pytest.mark.parametrize("title", HOSTILE_TITLES)
def test_our_line_widths_never_undercount_rich_at_every_layout_size(title: str) -> None:
    item = row(1, title=title)
    for width, height in layout_sizes()[::7]:
        s = State([item], now=NOW, warning=title, has_result_file=True)
        for line in s.view((width, height)):
            assert cell_len(line) <= width, (width, height, line)
            assert cells.cell_len(line) >= cell_len(line)
