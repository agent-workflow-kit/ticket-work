"""The Textual shell of ``browse`` (needs the extra; skipped without it, run in CI)."""

from __future__ import annotations

import asyncio
import signal
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from tests.helpers import require_textual

require_textual()

from textual.widgets import Footer, Header, Static  # noqa: E402

from ticket_work.browse import app as browse_app  # noqa: E402
from ticket_work.browse.interrupt import Interrupt  # noqa: E402

SIZE = (80, 24)


def drive(scenario: Callable[[Any, Any], Awaitable[None]], **kwargs: Any) -> Any:
    """Run ``scenario(app, pilot)`` headless; returns the app after it ended."""
    app = browse_app.BrowseApp(Interrupt(), **kwargs)

    async def main() -> None:
        async with app.run_test(size=SIZE) as pilot:
            await scenario(app, pilot)

    asyncio.run(asyncio.wait_for(main(), timeout=30))
    return app


def test_the_shell_has_a_header_and_a_footer_and_says_what_it_is() -> None:
    seen: dict[str, Any] = {}

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.pause()
        seen["header"] = len(app.query(Header))
        seen["footer"] = len(app.query(Footer))
        seen["body"] = str(app.query_one("#body", Static).content)
        await pilot.press("q")

    app = drive(scenario)
    assert seen["header"] == 1 and seen["footer"] == 1
    assert "ticket-work list" in seen["body"] and "q to quit" in seen["body"]
    assert app.return_code == 0


@pytest.mark.parametrize("key", ["q", "ctrl+q", "ctrl+c"])
def test_the_quit_keys_end_with_zero(key: str) -> None:
    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press(key)

    assert drive(scenario).return_code == 0


def test_an_unbound_key_does_not_quit() -> None:
    seen: dict[str, Any] = {}

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.press("x", "y", "z")
        await pilot.pause()
        seen["running"] = app.is_running
        await pilot.press("q")

    drive(scenario)
    assert seen["running"] is True


def test_text_that_looks_like_markup_is_drawn_as_plain_text() -> None:
    hostile = "[@click=app.quit]x[/] [bold]y"
    seen: dict[str, Any] = {}

    async def scenario(app: Any, pilot: Any) -> None:
        await pilot.pause()
        seen["status"] = str(app.query_one("#status", Static).content)
        await pilot.click("#status")
        await pilot.pause()
        seen["running"] = app.is_running
        await pilot.press("q")

    drive(scenario, warning=hostile)
    assert hostile in seen["status"]
    assert seen["running"] is True  # the "link" in the text did nothing


@pytest.mark.parametrize(
    ("signum", "code"),
    [(signal.SIGHUP, 129), (signal.SIGINT, 130), (signal.SIGTERM, 143)],
)
def test_a_received_signal_ends_the_app_with_its_exit_code(
    signum: signal.Signals, code: int
) -> None:
    interrupt = Interrupt()
    app = browse_app.BrowseApp(interrupt)

    async def main() -> None:
        async with app.run_test(size=SIZE) as pilot:
            await pilot.pause()
            interrupt.received = int(signum)  # what the handler records
            app.check_interrupt()  # what the timer does on its tick
            await pilot.pause()

    asyncio.run(asyncio.wait_for(main(), timeout=30))
    assert app.return_code == code


def test_no_signal_means_the_check_does_nothing() -> None:
    async def scenario(app: Any, pilot: Any) -> None:
        app.check_interrupt()
        await pilot.pause()
        assert app.is_running
        await pilot.press("q")

    assert drive(scenario).return_code == 0


def test_the_theme_is_an_ansi_one_so_the_terminal_colors_show() -> None:
    seen: dict[str, Any] = {}

    async def scenario(app: Any, pilot: Any) -> None:
        seen["ansi"] = app.available_themes[app.theme].ansi
        await pilot.press("q")

    drive(scenario)
    assert seen["ansi"] is True


def test_the_command_palette_is_off() -> None:
    assert browse_app.BrowseApp.ENABLE_COMMAND_PALETTE is False


def test_a_crash_prints_no_traceback_and_ends_with_code_1(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Textual would print a traceback with the local variables once the terminal is restored."""

    class Broken(browse_app.BrowseApp):
        def on_mount(self) -> None:
            secret_local = "do-not-print-me"  # noqa: F841
            raise RuntimeError("boom")

    app = Broken(Interrupt())
    app.run(headless=True)
    captured = capsys.readouterr()
    assert app.return_code == 1
    assert "Traceback" not in captured.err + captured.out
    assert "do-not-print-me" not in captured.err + captured.out
