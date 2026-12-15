"""The Textual shell of ``browse``: one widget that shows the lines of the view model and a key
handler that feeds it (docs/design/browse-tui.md, BT-10: Textual is a thin layer).

This is the only module that imports Textual. Every string is drawn as plain text (markup off,
lines appended to a ``Text`` and never parsed), the theme is Textual's ANSI one so the terminal's
own colors show, the only styling is reverse video on the selected row (``NO_COLOR`` turns color
off in Textual itself and the lines carry nothing that depends on it), and nothing is written
anywhere.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.css.query import NoMatches
from textual.widgets import Static

from .interrupt import Interrupt
from .model import Quit, State

POLL_SECONDS = 0.1
KEY_NAMES = {"pageup": "pgup", "pagedown": "pgdn"}


def key_name(event: events.Key) -> str:
    """The name the view model knows: a printable character is itself, a space is ``space``, the
    rest are Textual's key names with ``pageup`` and ``pagedown`` shortened."""
    character = event.character
    if character is not None and character != " " and character.isprintable():
        return character
    return KEY_NAMES.get(event.key, event.key)


class BrowseApp(App[None]):
    TITLE = "ticket-work browse"
    ENABLE_COMMAND_PALETTE = False  # its screenshot command would write screen contents to disk
    CSS = "#body { width: 100%; height: 100%; padding: 0; margin: 0; }"
    BINDINGS = [
        Binding("ctrl+q", "press('ctrl+q')", "Quit", show=False, priority=True),
        Binding("ctrl+c", "press('ctrl+c')", "Quit", show=False, priority=True),
    ]

    def __init__(
        self,
        interrupt: Interrupt,
        *,
        warning: str | None = None,
        rows: Sequence[Any] = (),
        now: datetime | None = None,
        query_text: str | None = None,
        has_result_file: bool = False,
    ) -> None:
        super().__init__()
        self.theme = "ansi-dark"  # no fixed background: the terminal's own colors show
        self._interrupt = interrupt
        self.model = State(
            list(rows),
            now=now or datetime.now(UTC),
            query_text=query_text,
            warning=warning,
            has_result_file=has_result_file,
        )
        self.outcome: Quit | None = None  # how the user ended the screen, for the result file
        self._poll: Any = None
        self._seen_size: tuple[int, int] | None = None

    def compose(self) -> ComposeResult:
        yield Static("", id="body", markup=False)

    def on_mount(self) -> None:
        self._poll = self.set_interval(POLL_SECONDS, self.check_interrupt)
        self.check_interrupt()  # a signal that came before the first draw
        self.draw()

    def on_unmount(self) -> None:
        self.stop_timer()

    def stop_timer(self) -> None:
        if self._poll is not None:
            self._poll.stop()
            self._poll = None

    @property
    def timer_running(self) -> bool:
        """Whether the signal poll timer is running (it must be stopped on every exit path)."""
        return self._poll is not None

    def on_resize(self, event: events.Resize) -> None:
        # the app's own size can lag the event, so the event's is kept
        self._seen_size = (event.size.width, event.size.height)
        self.draw()

    @property
    def terminal_size(self) -> tuple[int, int]:
        return self._seen_size or (self.size.width, self.size.height)

    def on_key(self, event: events.Key) -> None:
        event.stop()
        self.press(key_name(event))

    def action_press(self, key: str) -> None:
        self.press(key)

    def press(self, key: str) -> None:
        size = self.terminal_size
        for effect in self.model.handle(key, size):
            self.outcome = effect
            self.exit(return_code=0)
            return
        self.draw()

    def draw(self) -> None:
        screen = self.model.view_state(self.terminal_size)
        text = Text(no_wrap=True, overflow="crop", end="")
        for position, line in enumerate(screen.lines):
            if position:
                text.append("\n")
            text.append(line, style="reverse" if position == screen.cursor else "")
        try:
            self.query_one("#body", Static).update(text)
        except NoMatches:  # a size event before the widget is mounted: the mount draws
            pass

    def check_interrupt(self) -> None:
        """End through the normal exit (which restores the terminal) once a signal was recorded."""
        code = self._interrupt.exit_code
        if code is not None:
            self.exit(return_code=code)

    def _print_error_renderables(self) -> None:
        """Textual would print a traceback with local variables here, after the terminal is
        restored; browse prints one sanitized line instead (``screen.run``)."""
        self._exit_renderables.clear()
