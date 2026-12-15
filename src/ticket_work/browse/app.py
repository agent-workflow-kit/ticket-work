"""The Textual shell of ``browse``: one widget that shows the lines of the view model and a key
handler that feeds it (docs/design/browse-tui.md, BT-10: Textual is a thin layer).

This is the only module that imports Textual. Every string is drawn as plain text (markup off,
lines appended to a ``Text`` and never parsed), the theme is Textual's ANSI one so the terminal's
own colors show, the only styling is reverse video on the selected row (``NO_COLOR`` turns color
off in Textual itself and the lines carry nothing that depends on it), and nothing is written
anywhere.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any

from rich.text import Text
from textual import events
from textual.app import App, ComposeResult, SuspendNotSupported
from textual.binding import Binding
from textual.css.query import NoMatches
from textual.widgets import Static

from .. import query
from . import actions
from .children import Runner, TerminalRunner
from .interrupt import Interrupt
from .model import (
    CancelAction,
    Effect,
    Quit,
    ReadDetail,
    ReadRows,
    RunAction,
    RunTerminal,
    State,
)
from .reads import Reads, Result
from .refresh import Refresher, Signature
from .source import Settings, Snapshot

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
        parsed: query.Query | None = None,
        settings: Settings | None = None,
        has_result_file: bool = False,
        snapshot: Snapshot | None = None,
        focus: str | None = None,
        reader: Callable[[], Snapshot] | None = None,
        detail_reader: Callable[[str], dict[str, Any] | None] | None = None,
        refresh_seconds: float | None = None,
        stat: Callable[[], Signature] | None = None,
        forward: actions.Forward | None = None,
        runner: Runner | None = None,
        terminal: TerminalRunner | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        super().__init__()
        self.theme = "ansi-dark"  # no fixed background: the terminal's own colors show
        self._interrupt = interrupt
        self._clock = clock
        self._wall = wall
        started = now or wall()
        self.model = State(
            list(snapshot.rows if snapshot is not None else rows),
            now=started,
            query_text=query_text,
            parsed=parsed,
            warning=warning,
            has_result_file=has_result_file,
            focus=focus,
            # no runner: no action can start
            forward=forward if runner is not None or terminal is not None else None,
            terminals=terminal is not None,
            mono=clock,
        )
        self._runner = runner
        self._terminal = terminal
        self._cancels: dict[int, threading.Event] = {}
        self._start_effects: list[Effect] = []
        if snapshot is not None:
            self._start_effects = self.model.apply_snapshot(snapshot, started)
        self._reader = reader
        self._settings = settings  # what a read depends on besides the store (the toggle ``a``)
        self._rows_key: str | None = None  # the retention a list read in flight was made with
        self._reread = False  # a read is wanted again once the one in flight is collected
        self._detail_reader = detail_reader
        self.reads = Reads()
        self.refresher = Refresher(refresh_seconds, stat or (lambda: (None, None)))
        self.outcome: Quit | None = None  # how the user ended the screen, for the result file
        self._poll: Any = None
        self._seen_size: tuple[int, int] | None = None
        self._drawn: tuple[Any, ...] | None = None
        self._ending = False
        self._input_cutoff = 0.0  # keys created before this (monotonic time) are never acted on
        self._joined: bool | None = None  # whether the read threads had all ended at the stop

    def compose(self) -> ComposeResult:
        yield Static("", id="body", markup=False)

    def on_mount(self) -> None:
        self.refresher.begin_read(self._clock())  # the rows came from a read just before
        self._poll = self.set_interval(POLL_SECONDS, self.tick)
        self.check_interrupt()  # a signal that came before the first draw
        self.dispatch(self._start_effects)
        self._start_effects = []
        self.draw()

    def on_unmount(self) -> None:
        self.stop_timer()
        self.shutdown_reads()

    def shutdown_reads(self) -> bool:
        """Stop the read worker and join its threads (every exit path ends here; safe to repeat:
        the first answer is kept, so a thread that does not end is waited for once). True when
        none is left running."""
        if self._joined is None:
            for flag in list(self._cancels.values()):  # a child still running is stopped by group
                flag.set()
            self._joined = self.reads.stop()
        return self._joined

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

    async def on_event(self, event: events.Event) -> None:
        """Input that Textual had already read when a terminal child took the screen is dropped:
        the keys of the human were meant for the screen as it was, and a quit among them must not
        act once the child is done (docs/interface.md, browse (50))."""
        if isinstance(event, events.Key | events.Paste) and event.time < self._input_cutoff:
            return
        await super().on_event(event)

    def on_key(self, event: events.Key) -> None:
        event.stop()
        self.press(key_name(event))

    def on_paste(self, event: events.Paste) -> None:
        """A bracketed paste is plain text for the open line or filter (control characters are
        dropped by the model) and nothing otherwise; no escape sequence is ever interpreted."""
        event.stop()
        self.dispatch(self.model.paste(event.text))
        self.draw()

    def action_press(self, key: str) -> None:
        self.press(key)

    def press(self, key: str) -> None:
        self.dispatch(self.model.handle(key, self.terminal_size))
        self.draw()

    def dispatch(self, effects: list[Effect]) -> None:
        """Run the reads first, then end the screen when a ``Quit`` is among the effects."""
        ending: Quit | None = None
        for effect in effects:
            if isinstance(effect, Quit):
                ending = effect
            elif isinstance(effect, ReadRows):
                self.start_rows_read(after_write=effect.after_write)
            elif isinstance(effect, ReadDetail):
                self.start_detail_read(effect.work_id)
            elif isinstance(effect, RunAction):
                self.start_action(effect.spec, effect.token)
            elif isinstance(effect, RunTerminal):
                self.run_terminal(effect.spec)
            elif isinstance(effect, CancelAction):
                flag = self._cancels.get(effect.token)
                if flag is not None:
                    flag.set()
        if ending is not None:
            self.outcome = ending
            self._ending = True
            self.exit(return_code=0)

    # --- reads ----------------------------------------------------------------------------------

    @property
    def _retention_key(self) -> str:
        return "all" if self.model.all_items else "age"

    def start_rows_read(self, after_write: bool = False) -> None:
        if self._reader is None:
            return
        if self.reads.busy("rows"):
            # the one in flight answers for the other setting, or it does not (a toggled back);
            # after a write it may have been made before the write, so it never answers
            self._reread = after_write or self._rows_key != self._retention_key
            return
        self.refresher.begin_read(self._clock())
        if self._settings is not None:
            self._settings.all_items = self.model.all_items  # set here, read when the worker starts
        self._rows_key = self._retention_key
        self.reads.submit("rows", self._reader, key=self._rows_key)

    def start_detail_read(self, work_id: str) -> None:
        reader = self._detail_reader
        if reader is None:
            self.model.apply_detail(work_id, None, "unavailable")
            return
        if self.reads.busy("detail", work_id, any_key=False):
            return  # one is already out for this item: its answer shows
        self.reads.submit("detail", lambda: reader(work_id), key=work_id)

    def start_action(self, spec: actions.Spec, token: int) -> None:
        """Run a captured command in a worker through the runner; the answer is collected by the
        timer like a read. Anything that cannot start is answered at once with a code."""
        runner, forward = self._runner, self.model.forward
        if runner is None or forward is None:
            self.dispatch(self.model.apply_action(token, None, "internal"))
            return
        try:
            args = actions.argv(spec, forward)
        except ValueError:  # the model checked every value: this is a bug, shown and not run
            self.dispatch(self.model.apply_action(token, None, "internal"))
            return
        flag = threading.Event()
        self._cancels[token] = flag
        stdin = spec.stdin
        self.reads.submit("action", lambda: runner(args, stdin, flag.is_set), key=str(token))

    def run_terminal(self, spec: actions.TerminalSpec) -> None:
        """Run a command on the terminal (A-4): the screen is suspended (Textual leaves the
        alternate screen and raw mode and stops reading input), the gateway runs the child and
        waits for it, and the screen comes back and re-reads the list. The event loop is blocked
        meanwhile, so no key of this screen can arrive (typeahead is discarded by the gateway, and
        what Textual had read before the suspend is dropped by ``on_event``), a SIGINT sent to this
        process does nothing and SIGHUP and SIGTERM are forwarded to the child's group by the
        gateway's wait and then end this screen through ``check_interrupt``. A hangup of the
        terminal that the gateway found is recorded here as SIGHUP."""
        runner, forward = self._terminal, self.model.forward
        if runner is None or forward is None:
            self.model.status = "no terminal command can run here"
            return
        try:
            args = actions.terminal_argv(spec, forward)
            notice = actions.terminal_notice(spec, forward)
        except ValueError:  # the model checked every value: this is a bug, shown and not run
            self.model.status = "this item cannot be passed to a command"
            return
        try:
            with self.suspend(), self._interrupt.child_running():
                outcome = runner(
                    args, actions.terminal_label(spec), notice, self._interrupt.pending
                )
                # Textual's input thread is stopped for the suspend: every key it had read is
                # older than this moment and every later one is newer
                self._input_cutoff = time.monotonic()
        except SuspendNotSupported:
            self.model.status = "this terminal cannot suspend the screen; nothing was run"
            return
        if outcome.interrupted is not None:  # also a hangup that came with no signal
            self._interrupt.record(outcome.interrupted)
        self.check_interrupt()  # a signal that ended the child ends the screen with its code
        if self._ending:  # also a signal that came during the pause line: no read, no repaint
            return
        self._drawn = None  # the screen is repainted whole, whatever the child left on it
        self.refresh(layout=True)
        self.dispatch(self.model.apply_terminal(spec, outcome))

    def collect(self) -> None:
        """Apply the answers the worker has produced (called by the timer, never by a thread)."""
        for result in self.reads.poll():
            self.apply(result)
        if self._reread and not self.reads.busy("rows"):
            self._reread = False
            self.start_rows_read()

    def apply(self, result: Result) -> None:
        if result.kind == "action":
            token = int(result.key) if result.key is not None and result.key.isdigit() else -1
            self._cancels.pop(token, None)
            self.dispatch(self.model.apply_action(token, result.value, result.error))
        elif result.kind == "rows":
            if result.key != self._retention_key:  # made for a setting that has changed since
                self._reread = True
            elif result.error is not None:
                self.model.read_failed(result.error, self._wall())
                self.refresher.read_failed()
            else:
                self.refresher.read_succeeded()
                self.dispatch(self.model.apply_snapshot(result.value, self._wall()))
                if self.model.stale is not None:  # the rows arrived but the query cost too much
                    self.refresher.read_failed()
        elif result.key is not None:
            gone = result.error is None and result.value is None
            self.model.apply_detail(result.key, result.value, result.error, gone=gone)

    def tick(self) -> None:
        """The timer: signals, finished reads, the refresh decision, the age of the data."""
        self.check_interrupt()
        if self._ending:
            return
        self.collect()
        self.model.tick(self._wall())
        if self.refresher.due(self._clock()):
            self.start_rows_read()
        self.draw()

    def draw(self) -> None:
        screen = self.model.view_state(self.terminal_size)
        shown = (tuple(screen.lines), screen.cursor, screen.cursor_chars)
        if shown == self._drawn:
            return
        text = Text(no_wrap=True, overflow="crop", end="")
        for position, line in enumerate(screen.lines):
            if position:
                text.append("\n")
            if position == screen.cursor and screen.cursor_chars is not None:
                text.append(line[: screen.cursor_chars], style="reverse")
                text.append(line[screen.cursor_chars :])
            else:
                text.append(line, style="reverse" if position == screen.cursor else "")
        try:
            self.query_one("#body", Static).update(text)
            self._drawn = shown
        except NoMatches:  # a size event before the widget is mounted: the mount draws
            pass

    def check_interrupt(self) -> None:
        """End through the normal exit (which restores the terminal) once a signal was recorded."""
        code = self._interrupt.exit_code
        if code is not None:
            self._ending = True
            self.exit(return_code=code)

    def _print_error_renderables(self) -> None:
        """Textual would print a traceback with local variables here, after the terminal is
        restored; browse prints one sanitized line instead (``screen.run``)."""
        self._exit_renderables.clear()
