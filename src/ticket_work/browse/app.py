"""The Textual shell of ``browse``: a header, a one-line status, a body and a footer, and ``q``.

This is the only module that imports Textual. Every string is drawn as plain text (markup off), the
theme is Textual's ANSI one so the terminal's own colors show, and nothing is written anywhere.
"""

from __future__ import annotations

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.widgets import Footer, Header, Static

from .interrupt import Interrupt

POLL_SECONDS = 0.1
BODY = (
    "No work item list yet in this version of browse.\n"
    "Use `ticket-work list` and `ticket-work show KEY` meanwhile.\n"
    "Press q to quit."
)


class BrowseApp(App[None]):
    TITLE = "ticket-work browse"
    ENABLE_COMMAND_PALETTE = False  # its screenshot command would write screen contents to disk
    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("ctrl+q", "quit", "Quit", show=False, priority=True),
        Binding("ctrl+c", "quit", "Quit", show=False, priority=True),
    ]

    def __init__(self, interrupt: Interrupt, *, warning: str | None = None) -> None:
        super().__init__()
        self.theme = "ansi-dark"  # no fixed background: the terminal's own colors show
        self._interrupt = interrupt
        self._warning = warning or ""

    def compose(self) -> ComposeResult:
        yield Header(show_clock=False)
        yield Static(self._warning, id="status", markup=False)
        yield Static(BODY, id="body", markup=False)
        yield Footer()

    def on_mount(self) -> None:
        self.set_interval(POLL_SECONDS, self.check_interrupt)
        self.check_interrupt()  # a signal that came before the first draw

    def check_interrupt(self) -> None:
        """End through the normal exit (which restores the terminal) once a signal was recorded."""
        code = self._interrupt.exit_code
        if code is not None:
            self.exit(return_code=code)

    def _print_error_renderables(self) -> None:
        """Textual would print a traceback with local variables here, after the terminal is
        restored; browse prints one sanitized line instead (``screen.run``)."""
        self._exit_renderables.clear()
