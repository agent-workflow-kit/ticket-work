"""The view model of ``browse``: state, a ``handle(key, size)`` reducer and ``view(size)`` that
returns the screen as lines of plain text (docs/design/browse-tui.md, Screens and states).

No Textual and no Rich import (BT-10), no terminal, no clock and no store: the rows and the time
come in as arguments, so every size from 1x1 up is testable as a pure function. Nothing in a line
carries styling or color; a mark, the selection, attention and a pull request state are words and
symbols, so the screen is complete with ``NO_COLOR``. Every text taken from a row passes the one
output sanitizer and is cut by cell width.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from .. import query
from ..sanitize import sanitize_text
from . import actions, cells, detail
from . import panel as panels
from .keys import BINDINGS, binding_for

if TYPE_CHECKING:
    from .source import Snapshot

ACTION_KEYS = ("l", "L", "P", "U", "d")
TERMINAL_KEYS = {
    "s": "sync",
    "S": "restart",
    "u": "resume",
    "x": "stop",
    "c": "confirm",
    "X": "reject",
}  # the terminal children (A-4): the key and the kind of ``actions.TerminalSpec``
ANSWER_CAP = 4000  # characters of the answer box (at most 16000 bytes, far under 64 KiB)
MIN_WIDTH = 40
MIN_HEIGHT = 10
TOO_SMALL = f"terminal too small (need {MIN_WIDTH}x{MIN_HEIGHT})"
EMPTY_STORE = "No work items. Start one with `ticket-work start`."
TEXT_LIMIT = 512  # a shown text is cut here before it is cut to its cell width
ID_WIDTH = 14
PHASE_WIDTH = 10
ATTN_WIDTH = 4
PR_WIDTH = 16
AGE_WIDTH = 5
PR_MIN_WIDTH = 60  # below this the pr column goes
TITLE_MIN_WIDTH = 80  # below this the title goes (it goes first)
SIDE_MIN_WIDTH = 100  # from here the pane sits to the right of the list
LIST_MIN_WIDTH = 50  # the list keeps at least this much beside the pane
SEPARATOR = " | "
NOTE_WIDTH = 9  # "[changed]"
NOTE = "[changed]"
SECTION_KEYS = ("1", "2", "3", "4", "5")
PR_STATES = ("open", "closed", "merged", "draft")
PR_STATE_CELLS = 7  # "unread" is the longest state shown; anything longer is cut
_WORK_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_PR_NUMBER = (
    re.compile(r"/(?:pull|merge_requests)/(\d+)(?!\d)"),
    re.compile(r"[/#](\d+)\s*$"),
)


@dataclass(frozen=True)
class Quit:
    """End the screen with exit 0. ``intent`` and ``selected`` are the result file's content
    (written only when one was asked for)."""

    intent: str
    selected: tuple[str, ...]


@dataclass(frozen=True)
class ReadRows:
    """Re-read the list now (``r``); the screen runs it in a worker. ``after_write`` marks the
    read that follows a write: it is never answered by a read already in flight (that one may
    have been made before the write)."""

    after_write: bool = False


@dataclass(frozen=True)
class ReadDetail:
    """Read the ``show`` object of this work item in a worker."""

    work_id: str


@dataclass(frozen=True)
class RunAction:
    """Run this captured command as a child (``token`` names the run: an answer for another token
    is dropped)."""

    spec: actions.Spec
    token: int


@dataclass(frozen=True)
class CancelAction:
    """Stop the child of this run (a dry run or a preview the human walked away from)."""

    token: int


@dataclass(frozen=True)
class RunTerminal:
    """Run this command on the terminal with the screen suspended (A-4). It is synchronous: the
    screen asks nothing and reads no key until the child and its pause line are over, and the list
    is read again after it (``apply_terminal``)."""

    spec: actions.TerminalSpec


Effect = Quit | ReadRows | ReadDetail | RunAction | CancelAction | RunTerminal


@dataclass(frozen=True)
class Screen:
    lines: list[str]
    cursor: int | None  # the index of the selected line, None when no row is shown selected
    # with the pane beside the list, the number of characters of the cursor line that belong to
    # the list (the highlight stops there); None when the line is the list's alone
    cursor_chars: int | None = None


def _clean(value: object, limit: int = TEXT_LIMIT) -> str:
    return sanitize_text(value if isinstance(value, str) else "", limit=limit)


def _clock(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%H:%M:%SZ")


def _since(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    return f"{seconds // 3600}h"


def _count(n: int) -> str:
    return f"{n} item" + ("" if n == 1 else "s")


def _row_id(item: object) -> str | None:
    """The id of a row when it is a work id (the grammar of schemas/defs.json); a row with any
    other id is shown but can be neither marked nor opened, so nothing else can reach the result
    file."""
    value = item.get("id") if isinstance(item, Mapping) else None
    return value if isinstance(value, str) and _WORK_ID.fullmatch(value) else None


def _age(item: Mapping[str, Any], now: datetime) -> str:
    stamp = query.parse_ts(item.get("updated"))
    if stamp is None:
        return "?"
    seconds = max(0, int((now - stamp).total_seconds()))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 48 * 3600:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def _attention(item: Mapping[str, Any]) -> str:
    value = item.get("attention")
    if value is None:
        return "-"
    if not isinstance(value, list):
        return "?"
    return f"!{len(value)}" if value else "-"


def _pr_number(ref: object, room: int) -> str:
    """``#N`` from ``...#N``, ``.../pull/N``, ``.../merge_requests/N`` or trailing digits; else the
    last path piece of the reference. Always at most ``room`` cells."""
    text = _clean(ref, 200)
    for pattern in _PR_NUMBER:
        found = pattern.search(text)
        if found:
            return cells.cut("#" + found.group(1), room)
    return cells.cut(text.rstrip("/").rsplit("/", 1)[-1] or "?", room)


def _pr(item: Mapping[str, Any]) -> str:
    """The first counting pull request as ``#N state``, plus ``+k`` for k more counting ones."""
    prs = item.get("prs")
    if not isinstance(prs, list):
        return "-" if prs is None else "?"
    counting = [p for p in prs if isinstance(p, Mapping) and p.get("counts") is True]
    if not counting:
        return "-"
    first = counting[0]
    if first.get("draft") is True:
        state = "draft"
    else:
        raw = first.get("pr_state")
        state = (
            cells.cut(_clean(raw, 12), PR_STATE_CELLS) if isinstance(raw, str) and raw else "unread"
        )
    more = f" +{len(counting) - 1}" if len(counting) > 1 else ""
    suffix = f" {state}{more}"  # never cut: the state is the part that must stay visible
    return _pr_number(first.get("pr"), max(1, PR_WIDTH - cells.cell_len(suffix))) + suffix


def _wrap(text: str, width: int) -> list[str]:
    """Greedy word wrap by cell width; a word longer than the width is cut into pieces. Leading
    spaces are kept (every line of the text is indented by them) and a blank text is one empty
    line, so the layout of a report survives. Widths add up per character, so nothing is measured
    twice."""
    if width <= 0:
        return []
    body = text.lstrip(" ")
    if not body:
        return [""]
    lead = " " * min(len(text) - len(body), max(0, width - 1))
    room = width - len(lead)
    out: list[str] = []
    current = ""
    used = 0
    for word in body.split(" "):
        size = cells.cell_len(word)
        while size > room:
            if current:
                out.append(lead + current)
                current, used = "", 0
            cut = 0
            taken = 0
            for ch in word:
                step = cells.char_width(ch)
                if taken + step > room:
                    break
                taken += step
                cut += 1
            if not cut:  # a character wider than the width: nothing fits
                return out
            out.append(lead + word[:cut])
            word = word[cut:]
            size -= taken
        if not current:
            current, used = word, size
        elif used + 1 + size <= room:
            current, used = f"{current} {word}", used + 1 + size
        else:
            out.append(lead + current)
            current, used = word, size
    if current:
        out.append(lead + current)
    return out


@dataclass
class State:
    rows: list[Any]
    now: datetime
    query_text: str | None = None
    warning: str | None = None
    has_result_file: bool = False
    index: int = 0
    top: int = 0
    marks: set[str] = field(default_factory=set)
    help_open: bool = False
    help_top: int = 0
    status: str = ""
    focus: str | None = None  # --focus, until the first successful read has resolved it
    pane_open: bool = False
    detail_top: int = 0
    sections_open: set[int] = field(default_factory=lambda: set(range(len(detail.TITLES))))
    detail: dict[str, Any] | None = None
    detail_id: str | None = None
    detail_state: str = "idle"  # idle, loading, ready, failed, gone
    detail_error: str | None = None
    read_at: datetime | None = None  # the time of the last successful read
    clock: datetime | None = None  # the time of the last tick, for the age of the data
    stale: tuple[str, datetime] | None = None  # the code and time of the last failed read
    changed: set[str] = field(default_factory=set)
    # (items in the store, hidden by the age rule, hidden by the query) of an empty result
    empty: tuple[int, int, int] | None = None
    # the query in force (parsed from ``query_text``), the ``/`` filter, the retention toggle and
    # the rows both are applied to: every row the retention rule shows, before the query
    parsed: query.Query | None = None
    text_filter: str = ""
    all_items: bool = False
    universe: list[Any] | None = None
    aged_out: int = 0
    # the open query panel, the open ``/`` input, and the session's applied queries (memory only)
    panel: panels.Panel | None = None
    filter_line: panels.Line | None = None
    history: list[str] = field(default_factory=list)
    # the captured actions: what every child is given (None: none can run), the open dialog or text
    # box, the run it waits for, the write in flight (a quit is refused meanwhile) and the clock the
    # 300 ms rule reads
    forward: actions.Forward | None = None
    dialog: actions.Dialog | None = None
    action_token: int = 0
    writing: actions.Spec | None = None
    terminals: bool = False  # whether a terminal runner exists (the keys ``s S u c x X`` need it)
    mono: Callable[[], float] = time.monotonic

    def __post_init__(self) -> None:
        self.rows = list(self.rows)
        # the pane's wrapped lines, kept while nothing they depend on changes (the screen asks on
        # every tick); the entry holds the objects its key names by identity
        self._pane_cache: tuple[tuple[Any, ...], tuple[Any, ...], list[str]] | None = None

    # --- state ----------------------------------------------------------------------------------

    @property
    def selected_id(self) -> str | None:
        if not 0 <= self.index < len(self.rows):
            return None
        return _row_id(self.rows[self.index])

    def set_rows(
        self,
        rows: Sequence[Any],
        now: datetime,
        *,
        mark_changed: bool = True,
        marks_in: set[str] | None = None,
    ) -> None:
        """Replace the rows (a re-read): the selection stays on the same id while that item is
        listed, else moves to the nearest row and says so; marks of vanished items are dropped
        (``marks_in``: the ids a mark may stay on, when more items exist than are listed)."""
        before = self.selected_id
        old_index = self.index
        previous: dict[str, Any] = {}
        for old in self.rows:
            old_id = _row_id(old)
            if old_id is not None:
                previous[old_id] = old
        self.rows = list(rows)
        self.now = now
        current: dict[str, Any] = {}  # the first row of an id, built once
        for new in self.rows:
            new_id = _row_id(new)
            if new_id is not None:
                current.setdefault(new_id, new)
        self.changed = (
            {i for i, r in current.items() if i not in previous or previous[i] != r}
            if mark_changed
            else set()
        )
        self.marks &= current.keys() if marks_in is None else marks_in
        if before is not None:
            for position, item in enumerate(self.rows):
                if _row_id(item) == before:
                    self.index = position
                    return
            if self.rows:
                self.status = "the selected item is no longer listed; moved to the nearest row"
        self.index = max(0, min(old_index, len(self.rows) - 1))

    def apply_snapshot(self, snapshot: Snapshot, now: datetime) -> list[Effect]:
        """A successful read: new rows, the stale mark cleared, the counts of an empty result and,
        once, the answer to ``--focus``. Returns the detail read the open pane needs (none while
        the selected item is unchanged)."""
        if snapshot.universe is None:
            self.set_rows(snapshot.rows, now)
        else:
            try:
                shown = panels.select_rows(snapshot.universe, self.parsed, self.text_filter, now)
            except query.QueryError as exc:  # the query costs too much on the new data
                self.read_failed(exc.reason, now)
                return []
            self.universe = list(snapshot.universe)
            self.aged_out = snapshot.aged_out
            self.set_rows(shown, now, marks_in=self._universe_ids())
        if self.panel is not None:  # the counts of an open panel follow the new rows
            self.panel.recompute(self._base(), now)
        self.stale = None
        self.read_at = now
        self.clock = now
        if self.rows:
            self.empty = None
        elif snapshot.universe is None:
            self.empty = (snapshot.total, snapshot.hidden_by_age, snapshot.hidden_by_query)
        else:
            shown_count = len(snapshot.universe)
            self.empty = (shown_count + snapshot.aged_out, snapshot.aged_out, shown_count)
        effects: list[Effect] = []
        if snapshot.focus is not None and self.focus is not None:
            effects += self._resolve_focus(snapshot.focus)
        if effects:
            return effects
        return self._pane_effects()

    def _pane_effects(self) -> list[Effect]:
        """The detail read the open pane needs after the rows changed (none while the selected
        item is unchanged)."""
        effects: list[Effect] = []
        if self.pane_open:
            selected = self.selected_id
            if selected is None:
                self._clear_detail()
            elif selected != self.detail_id:
                self._start_detail(selected)
                effects.append(ReadDetail(selected))
            elif selected in self.changed:
                effects.append(ReadDetail(selected))
        return effects

    def _resolve_focus(self, found: Any) -> list[Effect]:
        typed = _clean(self.focus, 80)
        self.focus = None
        if found.kind == "found" and found.work_id is not None:
            for position, item in enumerate(self.rows):
                if _row_id(item) == found.work_id:
                    self.index = position
                    self._start_detail(found.work_id)
                    self.pane_open = True
                    return [ReadDetail(found.work_id)]
            self.status = f"{typed} is not listed (hidden by the query or the age rule)"
        elif found.kind == "ambiguous":
            shown = ", ".join(_clean(c, 80) for c in found.candidates[:3])
            self.status = f"{typed} matches several items ({shown}); name the site (site:KEY)"
        else:
            self.status = f"no work item matches {typed}"
        return []

    def read_failed(self, code: str, now: datetime) -> None:
        """A failed read: the rows stay, marked stale with the code, until the next success."""
        self.stale = (_clean(code, 40) or "internal", now)
        self.clock = now

    def tick(self, now: datetime) -> None:
        self.clock = now

    def _start_detail(self, work_id: str) -> None:
        self.detail_id = work_id
        self.detail = None
        self.detail_state = "loading"
        self.detail_error = None
        self.detail_top = 0

    def _clear_detail(self) -> None:
        self.detail_id = None
        self.detail = None
        self.detail_state = "idle"
        self.detail_error = None
        self.detail_top = 0

    def apply_detail(
        self, work_id: str, item: dict[str, Any] | None, error: str | None, *, gone: bool = False
    ) -> None:
        """An answer of a detail read. An answer for an item the pane no longer shows is dropped."""
        if not self.pane_open or work_id != self.detail_id:
            return
        if error is not None:
            self.detail_state = "failed"
            self.detail_error = _clean(error, 40) or "internal"
        elif gone or item is None:
            self.detail = None
            self.detail_state = "gone"
            self.detail_error = None
        else:
            self.detail = item
            self.detail_state = "ready"
            self.detail_error = None

    # --- reducer --------------------------------------------------------------------------------

    def handle(self, key: str, size: tuple[int, int]) -> list[Effect]:
        width, height = size
        if width < MIN_WIDTH or height < MIN_HEIGHT:
            return self._quit() if key in ("q", "ctrl+c") else []
        self.status = ""
        self.changed.clear()
        if key in ("ctrl+q", "ctrl+c"):
            return self._quit()
        if self.dialog is not None:
            return self._dialog_key(key)
        if self.panel is not None:
            return self._panel_key(key)
        if self.filter_line is not None:
            return self._filter_key(key)
        if self.pane_open and not self.help_open and key in SECTION_KEYS:
            self._toggle_section(int(key) - 1)
            return []
        binding = binding_for(key)
        if binding is None:
            return []
        if key in ("q", "ctrl+q", "ctrl+c"):
            return self._quit()
        if self.help_open:
            return self._help_key(key, height)
        if not binding.available:
            self.status = f"{key}: not available in this version of browse"
            return []
        if key == "?":
            self.help_open = True
            self.help_top = 0
        elif key == "space":
            self._mark()
        elif key == "o":
            return self._open()
        elif key == "enter":
            return self._toggle_pane()
        elif key == "r":
            return self._reread()
        elif key == "escape":
            if self.pane_open:
                self._close_pane()
            elif self.text_filter:
                self.text_filter = ""
                self.status = "filter cleared"
                return self._rederive()
        elif key == "F":
            self._open_panel()
        elif key == "/":
            self.filter_line = panels.Line(panels.FILTER_CAP, self.text_filter)
        elif key == "a":
            return self._toggle_retention()
        elif key in ACTION_KEYS:
            return self._action_key(key)
        elif key in TERMINAL_KEYS:
            return self._terminal_key(key)
        elif self.pane_open:
            self._scroll_pane(key, self._body_rows(height))
        else:
            self._move(key, self._body_rows(height))
        return []

    # --- captured actions -----------------------------------------------------------------------

    def _quit(self) -> list[Effect]:
        """Quit, except while a captured write runs: it is never cut off (A-6)."""
        if self.writing is not None:
            text = "a write is running; quit waits until it returns"
            self.status = text
            if self.dialog is not None:
                self.dialog.note = text
            return []
        return [Quit("back", ())]

    def _subject(self, work_id: str) -> str:
        item: Any = {}
        for candidate in self.rows:
            if _row_id(candidate) == work_id:
                item = candidate
                break
        phase = _clean(item.get("phase"), 40) if isinstance(item, Mapping) else ""
        title = _clean(item.get("title"), 200) if isinstance(item, Mapping) else ""
        return f"{work_id} [{phase or '?'}] {title}".rstrip()

    def _selected_for_action(self) -> str | None:
        if self.forward is None:
            self.status = "no action can run here: browse was started without a command runner"
            return None
        selected = self.selected_id
        if selected is None:
            self.status = "nothing to act on" if not self.rows else "this item has no id to act on"
            return None
        if not actions.work_id_ok(selected):
            self.status = "this item has an id no command can take"
            return None
        return selected

    def _action_key(self, key: str) -> list[Effect]:
        selected = self._selected_for_action()
        if selected is None:
            return []
        if key in ("l", "L") and not actions.ticket_key_ok(selected):
            self.status = f"{selected} is not a ticket key: link and unlink take a ticket key"
            return []
        subject = self._subject(selected)
        if key == "l":
            self.dialog = actions.Dialog(
                "box",
                "ticket-work browse - link a pull request",
                [subject, "type a pull request URL or host/project#N"],
                purpose="link",
                subject=subject,
                line=panels.Line(actions.MAX_REF_CHARS),
            )
        elif key == "U":
            self.dialog = actions.Dialog(
                "box",
                "ticket-work browse - answer the agent",
                [subject, "type the answer; it goes to the agent on standard input"],
                purpose="answer",
                subject=subject,
                line=panels.Line(ANSWER_CAP),
            )
        elif key == "L":
            self._open_picker(selected, subject)
        elif key == "P":
            return self._start_check(actions.Spec("prune", selected, dry_run=True), subject)
        else:  # d
            return self._start_check(actions.Spec("preview", selected, dry_run=True), subject)
        return []

    def _terminal_key(self, key: str) -> list[Effect]:
        """``s S u c x X``: the command runs on the terminal and asks its own question (BT-2), so
        no dialog of the TUI stands in front of it. ``c`` and ``X`` need a pending record of the
        item: one runs at once, several are chosen from a picker, none says so and runs nothing."""
        selected = self._selected_for_action()
        if selected is None:
            return []
        if not self.terminals:
            self.status = "no terminal command can run here: browse was started without a runner"
            return []
        kind = TERMINAL_KEYS[key]
        if kind not in ("confirm", "reject"):
            return self._run_terminal(actions.TerminalSpec(kind, selected))
        item = next((r for r in self.rows if _row_id(r) == selected), {})
        listed = item.get("pending") if isinstance(item, Mapping) else None
        records: list[str] = []
        for entry in listed if isinstance(listed, list) else []:  # pyright: ignore[reportUnknownVariableType]
            if isinstance(entry, str) and entry not in records:
                records.append(entry)
        records = [r for r in records if actions.pending_id_ok(r)]
        if not records:
            self.status = f"{selected} has no open pending record to {kind}"
            return []
        if len(records) == 1:
            return self._run_terminal(actions.TerminalSpec(kind, selected, records[0]))
        shown = records[:9]
        subject = self._subject(selected)
        lines = [subject, f"choose the pending record to {kind} (escape cancels):"]
        lines += [f"{n} {_clean(record, 40)}" for n, record in enumerate(shown, 1)]
        self.dialog = actions.Dialog(
            "pick",
            f"ticket-work browse - {kind}",
            lines,
            purpose=kind,
            subject=subject,
            choices=shown,
        )
        return []

    def _run_terminal(self, spec: actions.TerminalSpec) -> list[Effect]:
        forward = self.forward
        assert forward is not None  # _selected_for_action checked it
        try:
            self.status = actions.terminal_notice(spec, forward)
        except ValueError:  # a value of the wrong grammar: shown and not run
            self.status = "this item cannot be passed to a command"
            return []
        return [RunTerminal(spec)]

    def apply_terminal(
        self, spec: actions.TerminalSpec, outcome: actions.TerminalOutcome
    ) -> list[Effect]:
        """After a terminal child: the status line says what it did and the list is read again
        (an item the command may have changed is never patched into the rows). When a signal
        ended the child there is nothing to show: the screen ends with that signal."""
        if outcome.interrupted is not None:
            return []
        self.status = actions.terminal_result_line(spec, outcome)
        return [ReadRows(after_write=True)]

    def _open_picker(self, work_id: str, subject: str) -> None:
        item = next((r for r in self.rows if _row_id(r) == work_id), {})
        prs = item.get("prs") if isinstance(item, Mapping) else None
        found: list[tuple[str, str]] = []
        for entry in prs if isinstance(prs, list) else []:  # pyright: ignore[reportUnknownVariableType]
            ref = entry.get("pr") if isinstance(entry, Mapping) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            if (
                isinstance(ref, str)
                and ref
                and all(ref != seen for seen, _ in found)
                and actions.check_pr(ref) == (ref, None)
            ):
                state = entry.get("pr_state")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
                found.append((ref, _clean(state, 12) if isinstance(state, str) else "unread"))
        if not found:
            self.status = f"{work_id} has no linked pull request to unlink"
            return
        found = found[:9]
        lines = [subject, "choose the pull request to unlink (escape cancels):"]
        lines += [f"{n} {_clean(ref, 200)} ({shown})" for n, (ref, shown) in enumerate(found, 1)]
        self.dialog = actions.Dialog(
            "pick",
            "ticket-work browse - unlink a pull request",
            lines,
            purpose="unlink",
            subject=subject,
            choices=[ref for ref, _ in found],
        )

    def _start_check(self, spec: actions.Spec, subject: str) -> list[Effect]:
        """Open the dialog in its ``check`` state and run the dry run (the command's own answer
        becomes the dialog)."""
        self.action_token += 1
        self.dialog = actions.Dialog(
            "check",
            f"ticket-work browse - {spec.command}",
            [subject, "checking with --dry-run ...", "escape cancels"],
            subject=subject,
            dry=spec,
        )
        return [RunAction(spec, self.action_token)]

    def _dialog_key(self, key: str) -> list[Effect]:
        dialog = self.dialog
        assert dialog is not None
        if dialog.kind == "box":
            return self._box_key(dialog, key)
        if dialog.kind == "pick":
            if key == "escape":
                self.dialog = None
            elif len(key) == 1 and key in "123456789" and int(key) <= len(dialog.choices):
                selected = self._dialog_item()
                if selected is not None and dialog.purpose in ("confirm", "reject"):
                    chosen = dialog.choices[int(key) - 1]
                    self.dialog = None
                    return self._run_terminal(
                        actions.TerminalSpec(dialog.purpose, selected, chosen)
                    )
                if selected is not None:
                    spec = actions.Spec(
                        "unlink", selected, dialog.choices[int(key) - 1], dry_run=True
                    )
                    return self._start_check(spec, dialog.subject)
            return []
        if dialog.kind == "check":
            if key in ("escape", "n"):
                token = self.action_token
                self.dialog = None
                self.action_token += 1  # the late answer is dropped
                return [CancelAction(token)]
            return []
        if dialog.kind == "confirm":
            if key in ("escape", "n"):
                self.dialog = None
            elif key == "y":
                return self._confirmed(dialog)
            return []
        if dialog.kind in ("refused", "info"):
            if key in ("escape", "n"):
                self.dialog = None
            return []
        if key == "q":  # run: a write is in flight and nothing abandons it
            return self._quit()
        return []

    def _dialog_item(self) -> str | None:
        """The work id the dialog was opened for (its subject starts with it)."""
        dialog = self.dialog
        assert dialog is not None
        word = dialog.subject.split(" ", 1)[0]
        return word if actions.work_id_ok(word) else None

    def _box_key(self, dialog: actions.Dialog, key: str) -> list[Effect]:
        line = dialog.line
        assert line is not None
        if key == "escape":
            self.dialog = None
            return []
        if key == "enter":
            return self._box_submit(dialog, line.text)
        before = line.text
        if key == "backspace":
            line.backspace()
        elif key == "ctrl+u":
            line.clear()
        elif key == "space" or len(key) == 1:
            line.insert(" " if key == "space" else key)
        if line.text != before:
            dialog.note = ""
        return []

    def _box_submit(self, dialog: actions.Dialog, text: str) -> list[Effect]:
        selected = self._dialog_item()
        if selected is None:
            self.dialog = None
            self.status = "this item has an id no command can take"
            return []
        if dialog.purpose == "link":
            ref, why = actions.check_pr(text)
            if ref is None:
                dialog.note = f"not accepted: {why}"
                return []
            return self._start_check(
                actions.Spec("link", selected, ref, dry_run=True), dialog.subject
            )
        why = actions.check_answer(text)
        if why is not None:
            dialog.note = f"not accepted: {why}"
            return []
        spec = actions.Spec("resume", selected, answer=text)
        forward = self.forward
        assert forward is not None
        shown = _clean(text, 300)
        self.dialog = actions.Dialog(
            "confirm",
            "ticket-work browse - answer the agent",
            [
                dialog.subject,
                f"command: {actions.command_line(spec, forward)}",
                f"the answer ({len(text)} characters) goes on standard input: {shown}",
                f"contacts: {actions.contacted(spec)}",
                "no dry run is possible for an answer; y sends it   n or escape cancels",
            ],
            run=spec,
            subject=dialog.subject,
            opened_at=self.mono(),
            clip=(2, 3),  # the answer's own line may be clipped, never the command or contacts
        )
        return []

    def _confirmed(self, dialog: actions.Dialog) -> list[Effect]:
        """``y`` on a plan: dropped within 300 ms of the dialog opening, else the write runs."""
        spec = dialog.run
        if spec is None:
            return []
        if self.mono() - dialog.opened_at < actions.EARLY_Y_SECONDS:
            dialog.note = "ignored: y came too soon after the dialog opened; press y again"
            return []
        forward = self.forward
        assert forward is not None  # a dialog with a command only opens with a runner
        self.action_token += 1
        self.writing = spec
        self.dialog = actions.Dialog(
            "run",
            dialog.title,
            [
                dialog.subject,
                f"running: {actions.command_line(spec, forward)}",
                "quit waits until it returns",
            ],
            subject=dialog.subject,
        )
        return [RunAction(spec, self.action_token)]

    def apply_action(
        self, token: int, outcome: actions.Outcome | None, error: str | None = None
    ) -> list[Effect]:
        """The answer of a child. One for a run that was abandoned or replaced is dropped. A dry
        run becomes the dialog; a write ends with its result on the status line and a read of the
        list (an action that changes an item is never patched into the rows)."""
        if token != self.action_token:
            return []
        dialog = self.dialog
        if self.writing is not None:
            spec, self.writing = self.writing, None
            self.dialog = None
            ended = outcome or actions.Outcome(None, "", "", start_error=error or "internal")
            self.status = actions.result_line(spec, ended)
            return [ReadRows(after_write=True)]
        if dialog is None or dialog.kind != "check":
            return []
        ended = outcome or actions.Outcome(None, "", "", start_error=error or "internal")
        dry = dialog.dry
        if dry is None:
            return []
        built = actions.dialog_for(
            dry,
            dialog.subject,
            ended,
            self.forward,
        )
        built.opened_at = self.mono()
        self.dialog = built
        return []

    # --- query panel, filter and retention ------------------------------------------------------

    def _at(self) -> datetime:
        return self.clock or self.now

    def _base(self) -> list[Any]:
        """The rows a query is evaluated over: everything the retention rule shows."""
        return self.rows if self.universe is None else self.universe

    def _universe_ids(self) -> set[str]:
        return {i for i in (_row_id(r) for r in self._base()) if i is not None}

    def _rederive(self) -> list[Effect]:
        """Show the rows the query and the filter keep, from the rows in memory (nothing is read).
        A query that costs too much on a row changes nothing and says so."""
        if self.universe is None:
            self.universe = list(self.rows)
        try:
            shown = panels.select_rows(self.universe, self.parsed, self.text_filter, self._at())
        except query.QueryError as exc:
            self.status = f"not applied: {_clean(str(exc), 200)}"
            return []
        return self._show(shown)

    def _show(self, shown: list[Any]) -> list[Effect]:
        """Display ``shown`` (rows chosen from the universe in memory) and say, when it is empty,
        how many items the query or filter hid and how many the age rule did."""
        assert self.universe is not None
        self.set_rows(shown, self.now, mark_changed=False, marks_in=self._universe_ids())
        hidden = len(self.universe)
        self.empty = None if shown else (hidden + self.aged_out, self.aged_out, hidden)
        return self._pane_effects()

    def _toggle_retention(self) -> list[Effect]:
        self.all_items = not self.all_items
        self.status = (
            "showing finished items too"
            if self.all_items
            else "hiding finished items older than 24 hours"
        )
        return [ReadRows()]

    def _open_panel(self) -> None:
        opened = panels.Panel(panels.Line(panels.LINE_CAP, self.query_text or ""), self.history)
        opened.recompute(self._base(), self._at())
        self.panel = opened

    def _panel_key(self, key: str) -> list[Effect]:
        panel = self.panel
        assert panel is not None
        before = panel.line.text
        if key == "escape":
            self.panel = None
            return []
        if key == "enter":
            return self._apply_panel(panel)
        if key == "tab":
            panel.focus = "presets" if panel.focus == "line" else "line"
            return []
        if key == "ctrl+u":
            panel.line.clear()
            panel.recall = None
        elif panel.focus == "presets":
            self._preset_key(panel, key)
        elif key == "backspace":
            panel.line.backspace()
            panel.recall = None
        elif key in ("up", "down"):
            panel.step_history(older=key == "up")
        elif key == "space" or len(key) == 1:
            panel.line.insert(" " if key == "space" else key)
            panel.recall = None
        if panel.line.text != before:
            panel.note = ""
            panel.recompute(self._base(), self._at())
        return []

    @staticmethod
    def _preset_key(panel: panels.Panel, key: str) -> None:
        for number, _name, term in panels.PRESETS:
            if key == number:
                toggled = panels.toggle_term(panel.line.text, term)
                if toggled is None:
                    panel.note = "the line would be longer than the query limit"
                else:
                    panel.line.text = toggled
                    panel.recall = None

    def _apply_panel(self, panel: panels.Panel) -> list[Effect]:
        """Apply the line when it is a valid query that the rows in memory can evaluate; otherwise
        the panel stays open with the error and the displayed list does not change."""
        text = panel.line.text
        panel.recompute(self._base(), self._at())
        shown = panel.shown
        if shown.error is not None:
            return []
        if self.universe is None:
            self.universe = list(self.rows)
        try:
            rows = panels.select_rows(self.universe, shown.parsed, self.text_filter, self._at())
        except query.QueryError as exc:
            panel.shown = panels.Preview(total=len(self.universe), error=exc)
            return []
        self.parsed = shown.parsed
        self.query_text = text if text.strip() else None
        panels.remember(self.history, text)
        self.panel = None
        effects = self._show(rows)
        self.status = f"query applied: {_count(len(rows))}" if self.parsed else "query cleared"
        return effects

    def _filter_key(self, key: str) -> list[Effect]:
        line = self.filter_line
        assert line is not None
        if key == "enter":
            self.filter_line = None
            return []
        if key == "escape":
            self.filter_line = None
            self.text_filter = ""
            return self._rederive()
        before = line.text
        if key == "backspace":
            line.backspace()
        elif key == "ctrl+u":
            line.clear()
        elif key == "space" or len(key) == 1:
            line.insert(" " if key == "space" else key)
        if line.text == before:
            return []
        self.text_filter = line.text
        return self._rederive()

    def paste(self, text: str) -> list[Effect]:
        """Pasted text (a bracketed paste): plain characters for the open line or filter, with
        every control character dropped; ignored when neither is open."""
        if self.dialog is not None:
            if self.dialog.kind == "box" and self.dialog.line is not None:
                self.dialog.line.insert(re.sub(r"[\r\n\t]+", " ", text))  # a one-line box
                self.dialog.note = ""
        elif self.panel is not None and self.panel.focus == "line":
            self.panel.line.insert(text)
            self.panel.recall = None
            self.panel.note = ""
            self.panel.recompute(self._base(), self._at())
        elif self.filter_line is not None:
            self.filter_line.insert(text)
            self.text_filter = self.filter_line.text
            return self._rederive()
        return []

    def _toggle_pane(self) -> list[Effect]:
        if self.pane_open:
            self._close_pane()
            return []
        selected = self.selected_id
        if selected is None:
            self.status = "nothing to open" if not self.rows else "this item has no id to open"
            return []
        self.pane_open = True
        self._start_detail(selected)
        return [ReadDetail(selected)]

    def _close_pane(self) -> None:
        self.pane_open = False
        self._clear_detail()

    def _toggle_section(self, number: int) -> None:
        self.sections_open ^= {number}

    def _reread(self) -> list[Effect]:
        effects: list[Effect] = [ReadRows()]
        selected = self.selected_id
        if self.pane_open and selected is not None:
            effects.append(ReadDetail(selected))
        return effects

    def _scroll_pane(self, key: str, page: int) -> None:
        if key in ("up", "k"):
            self.detail_top = max(0, self.detail_top - 1)
        elif key in ("down", "j"):
            self.detail_top += 1
        elif key == "pgup":
            self.detail_top = max(0, self.detail_top - max(1, page - 1))
        elif key == "pgdn":
            self.detail_top += max(1, page - 1)
        elif key in ("home", "g"):
            self.detail_top = 0
        elif key in ("end", "G"):
            self.detail_top = 10**6  # clamped when drawn

    def _help_key(self, key: str, height: int) -> list[Effect]:
        page = max(1, height - 3)
        if key in ("escape", "?"):
            self.help_open = False
        elif key in ("down", "j"):
            self.help_top += 1
        elif key in ("up", "k"):
            self.help_top = max(0, self.help_top - 1)
        elif key == "pgdn":
            self.help_top += page
        elif key == "pgup":
            self.help_top = max(0, self.help_top - page)
        elif key in ("home", "g"):
            self.help_top = 0
        elif key in ("end", "G"):
            self.help_top = 10**6  # clamped when drawn
        return []

    def _move(self, key: str, page: int) -> None:
        last = len(self.rows) - 1
        if last < 0:
            return
        step = {
            "up": -1,
            "k": -1,
            "down": 1,
            "j": 1,
            "pgup": -max(1, page - 1),
            "pgdn": max(1, page - 1),
        }
        if key in step:
            self.index += step[key]
        elif key in ("home", "g"):
            self.index = 0
        elif key in ("end", "G"):
            self.index = last
        self.index = max(0, min(self.index, last))
        self.top = self._top_for(page)

    def _mark(self) -> None:
        selected = self.selected_id
        if selected is None:
            self.status = "nothing to mark" if not self.rows else "this item has no id to mark"
        elif selected in self.marks:
            self.marks.discard(selected)
        else:
            self.marks.add(selected)

    def _open(self) -> list[Effect]:
        if not self.has_result_file:
            self.status = "o needs --result-file; browse opens nothing itself"
            return []
        listed = (_row_id(r) for r in self.rows)
        chosen = list(dict.fromkeys(i for i in listed if i is not None and i in self.marks))
        if not chosen and self.marks:  # marks only on hidden items: nothing listed to open
            self.status = "no marked item is listed"
            return []
        if not chosen:
            selected = self.selected_id
            if selected is None:
                self.status = "nothing to open"
                return []
            chosen = [selected]
        return [Quit("open", tuple(chosen))]

    # --- view -----------------------------------------------------------------------------------

    @staticmethod
    def _body_rows(height: int) -> int:
        return max(1, height - 4)

    def _top_for(self, page: int) -> int:
        """The first visible row: ``top`` moved the least that shows the selection."""
        top = min(self.top, self.index)
        if self.index >= top + page:
            top = self.index - page + 1
        return max(0, min(top, len(self.rows) - page))

    def view(self, size: tuple[int, int]) -> list[str]:
        return self.view_state(size).lines

    def view_state(self, size: tuple[int, int]) -> Screen:
        width, height = size
        if width <= 0 or height <= 0:
            return Screen([], None)
        if width < MIN_WIDTH or height < MIN_HEIGHT:
            return Screen([cells.cut(TOO_SMALL, width)], None)
        if self.help_open:
            return Screen(self._help(width, height), None)
        if self.dialog is not None:
            return Screen(self._dialog_view(width, height), None)
        if self.panel is not None:
            return Screen(self._panel_view(width, height), None)
        return self._list(width, height)

    def _frame(
        self, width: int, header: str, body: list[str], footer: str, status: str
    ) -> list[str]:
        lines = [header, *body, status, footer]
        return [cells.cut(line, width) for line in lines]

    def _stale_text(self) -> str:
        if self.stale is None:
            return ""
        code, failed_at = self.stale
        text = f"read failed {_clock(failed_at)}"
        if self.read_at is not None:
            text += f", data from {_clock(self.read_at)}"
        return text

    def _header(self) -> str:
        parts = ["ticket-work browse"]
        if self.stale is not None:
            parts.append(f"[stale: {self.stale[0]}]")  # first, so a cut keeps it
        parts.append(_count(len(self.rows)))
        if self.all_items:
            parts.append("[all items]")
        if self.parsed is not None:
            parts.append("[query]")
        if self.text_filter:
            parts.append(f"[filter: {cells.cut(_clean(self.text_filter, 40), 24)}]")
        if self.marks:
            listed = sum(1 for r in self.rows if _row_id(r) in self.marks)
            hidden = len(self.marks) - listed
            parts.append(f"{listed} marked" + (f" (+{hidden} hidden)" if hidden else ""))
        if self.stale is not None:
            parts.append(self._stale_text())
        elif self.read_at is not None and self.clock is not None:
            parts.append(f"read {_since((self.clock - self.read_at).total_seconds())} ago")
        return "  ".join(parts)

    def _footer(self) -> str:
        if self.filter_line is not None:
            return "enter keeps the filter  escape clears it  ctrl+u empties the line"
        if self.pane_open:
            hints = ["esc close", "1-5 sections", "j k pgup pgdn scroll", "r refresh", "q quit"]
        else:
            hints = ["q quit", "? help", "j k move", "enter detail", "space mark", "r refresh"]
            if self.has_result_file:
                hints.append("o open")
            hints += ["F query", "/ filter", "a all", "l L P U d actions"]
        return "  ".join(hints)

    def _columns(self, width: int) -> list[tuple[str, int]]:
        columns = [("id", ID_WIDTH), ("phase", PHASE_WIDTH), ("attn", ATTN_WIDTH)]
        if width >= PR_MIN_WIDTH:
            columns.append(("pr", PR_WIDTH))
        columns.append(("age", AGE_WIDTH))
        if self.changed and width >= PR_MIN_WIDTH:
            columns.append(("note", NOTE_WIDTH))
            needed = 2 + sum(w + 1 for _, w in columns) - 1
            if needed > width:  # the note must show whole: the pr column makes room
                columns = [c for c in columns if c[0] != "pr"]
        if width >= TITLE_MIN_WIDTH:
            used = 2 + sum(w + 1 for _, w in columns)
            columns.append(("title", width - used))
        return columns

    def _cell(self, name: str, item: Mapping[str, Any]) -> str:
        if name == "id":
            return cells.cut(_row_id(item) or "?", ID_WIDTH, left=True)
        if name == "phase":
            return _clean(item.get("phase")) or "?"
        if name == "attn":
            return _attention(item)
        if name == "pr":
            return _pr(item)
        if name == "age":
            return _age(item, self.now)
        if name == "note":
            return NOTE if _row_id(item) in self.changed else ""
        return _clean(item.get("title"))

    def _empty_message(self) -> str:
        if self.rows:
            return ""
        if self.stale is not None and self.read_at is None:
            return f"the store could not be read ({self.stale[0]}); r retries"
        if self.empty is None:
            if self.query_text:
                return f"No work items match the query: {_clean(self.query_text)}"
            return EMPTY_STORE
        total, by_age, by_query = self.empty
        if total == 0:
            return EMPTY_STORE
        suffix = f" - filter: {_clean(self.text_filter)}" if self.text_filter else ""
        message = (
            f"{by_query} items hidden by the query and {by_age} by the age rule "
            "(`a` shows finished items)"
        )
        if self.query_text:
            message += f" - query: {_clean(self.query_text)}"
        return message + suffix

    def _status_text(self) -> str:
        if self.filter_line is not None:
            return "/" + _clean(self.filter_line.text, panels.FILTER_CAP) + "_"
        if self.status:
            return _clean(self.status, 300)
        parts: list[str] = []
        if self.stale is not None:  # a standing warning never hides the stale or changed notes
            parts.append(f"[stale: {self.stale[0]}] {self._stale_text()}; r retries")
        if self.changed:
            parts.append(f"{_count(len(self.changed))} changed")
        if self.warning:
            parts.append(_clean(self.warning, 300))
        return "  ".join(parts)

    def _list_body(self, width: int, room: int) -> tuple[list[str], int | None]:
        """The column header and ``room`` rows of the list in ``width`` cells: the lines and the
        index (in them) of the selected row."""
        columns = self._columns(width)
        head = "  " + " ".join(cells.fit(name, w) for name, w in columns)
        body: list[str] = [head]
        cursor: int | None = None
        if not self.rows:
            body.extend(_wrap(self._empty_message(), width)[:room])
        else:
            top = self._top_for(room)
            self.top = top
            for position in range(top, min(len(self.rows), top + room)):
                item = self.rows[position]
                item = item if isinstance(item, Mapping) else {}
                marker = ">" if position == self.index else " "
                mark = "*" if _row_id(item) in self.marks else " "
                text = (
                    marker
                    + mark
                    + " ".join(cells.fit(self._cell(name, item), w) for name, w in columns)
                )
                if position == self.index:
                    cursor = len(body)
                body.append(text.rstrip())
        body += [""] * (room + 1 - len(body))
        return body[: room + 1], cursor

    def _list(self, width: int, height: int) -> Screen:
        room = self._body_rows(height)  # rows below the column header
        status = self._status_text()
        if self.pane_open and width >= SIDE_MIN_WIDTH:
            left = max(LIST_MIN_WIDTH, width // 2)
            body, cursor = self._list_body(left, room)
            pane = self._pane_lines(width - left - len(SEPARATOR), room + 1)
            joined = [cells.fit(a, left) + SEPARATOR + b for a, b in zip(body, pane, strict=True)]
            chars = None if cursor is None else len(cells.fit(body[cursor], left))
            body = joined
        elif self.pane_open:
            body, cursor, chars = self._pane_lines(width, room + 1), None, None
        else:
            body, cursor = self._list_body(width, room)
            chars = None
        if not status and self.rows and not self.pane_open:
            status = f"item {self.index + 1} of {len(self.rows)}"
        elif not status and self.pane_open and self.selected_id is not None:
            status = f"item {self.index + 1} of {len(self.rows)}"
        lines = self._frame(width, self._header(), body, self._footer(), status)
        return Screen(lines, None if cursor is None else cursor + 1, chars)

    # --- the detail pane ------------------------------------------------------------------------

    def _pane_note(self) -> str:
        if self.detail_state == "failed":
            return f"detail read failed: {self.detail_error or 'internal'} (r retries)"
        if self.detail_state == "gone":
            return "this item is no longer in the store"
        return ""

    def _pane_content(
        self, width: int, selected: str | None, row: object, shown: dict[str, Any] | None
    ) -> list[str]:
        """Every line of the pane, wrapped to ``width``, before it is scrolled."""
        lines: list[str] = []
        note = self._pane_note()
        if note:
            lines += _wrap(note, width)
        if selected is None:
            lines.append("no item selected")
        else:
            for number, section in enumerate(detail.sections(row, shown)):
                opened = number in self.sections_open
                lines.append(f"[{'-' if opened else '+'}] {number + 1} {section.title}")
                if opened:
                    for text in section.lines:
                        lines += ["  " + piece for piece in _wrap(text, max(1, width - 2))]
        return lines

    def _pane_lines(self, width: int, height: int) -> list[str]:
        """The pane in exactly ``height`` lines of at most ``width`` cells: a head line, then the
        sections (the list row's data until the ``show`` answer arrives), scrolled."""
        if width <= 0 or height <= 0:
            return [""] * max(0, height)
        selected = self.selected_id
        row = self.rows[self.index] if 0 <= self.index < len(self.rows) else {}
        shown = self.detail if self.detail_state in ("ready", "failed") else None
        key = (
            width,
            selected,
            frozenset(self.sections_open),
            self.detail_state,
            self.detail_error,
            id(row),
            id(shown),
        )
        if self._pane_cache is not None and self._pane_cache[0] == key:
            lines = self._pane_cache[2]
        else:
            lines = self._pane_content(width, selected, row, shown)
            self._pane_cache = (key, (row, shown), lines)
        room = height - 1
        self.detail_top = max(0, min(self.detail_top, len(lines) - room))
        window = lines[self.detail_top : self.detail_top + room]
        more = f" [{self.detail_top + 1}-{self.detail_top + len(window)}/{len(lines)}]"
        head = "detail: " + (selected or "-")
        if len(lines) > room:
            head = cells.cut(head, max(1, width - len(more))) + more
        out = [head, *window]
        out += [""] * (height - len(out))
        return [cells.cut(line, width) for line in out]

    # --- the dialog and the text boxes ------------------------------------------------------------

    _DIALOG_FOOTERS = {
        "box": "enter accepts  escape cancels  ctrl+u clears",
        "pick": "1-9 chooses  escape cancels",
        "check": "escape cancels the check",
        "confirm": "y runs it  n or escape cancels",
        "refused": "escape closes",
        "info": "escape closes",
        "run": "running: quit waits until it returns",
    }

    def _dialog_view(self, width: int, height: int) -> list[str]:
        dialog = self.dialog
        assert dialog is not None
        start, end = dialog.clip
        wrapped = [_wrap(text, width) for text in dialog.lines]
        before = [row for piece in wrapped[:start] for row in piece]
        clipped = [row for piece in wrapped[start:end] for row in piece]
        footer = self._DIALOG_FOOTERS.get(dialog.kind, "")
        tail = wrapped[end:]
        if tail and " ".join(dialog.lines[-1].split()) == " ".join(footer.split()):
            tail = tail[:-1]  # the footer already shows this hint: show it once
        after = [row for piece in tail for row in piece]
        if dialog.kind == "box" and dialog.line is not None:
            shown = _clean(dialog.line.text, panels.LINE_CAP * 4)
            after.append("> " + cells.cut(shown, max(1, width - 3), left=True) + "_")
        if dialog.note:
            after += _wrap(_clean(dialog.note, 300), width)
        room = max(0, height - 2)
        after = after[max(0, len(after) - max(0, room - (1 if clipped else 0))) :]
        need = 1 if clipped else 0  # one plan row, or a "... n more" row, always stays
        allowed = max(0, room - len(after) - need)
        if len(before) > allowed:  # the command gives way before the plan or contacts do
            before = before[:allowed]
            if before:
                before[-1] = cells.cut(before[-1], max(1, width - 1)) + "…"
        space = room - len(before) - len(after)
        if len(clipped) > space:  # only the variable lines give way: the rest is always shown
            keep = max(0, space - 1)
            hidden = len(clipped) - keep
            clipped = [*clipped[:keep], f"... {hidden} more"] if space > 0 else []
        body = [*before, *clipped, *after]
        rows = body[:room]
        rows += [""] * (room - len(rows))
        frame = [dialog.title, *rows, footer]
        return [cells.cut(line, width) for line in frame]

    # --- the query panel ------------------------------------------------------------------------

    def _panel_view(self, width: int, height: int) -> list[str]:
        panel = self.panel
        assert panel is not None
        text = panel.line.text
        shown = panel.shown
        room = max(1, width - 3)
        shown_text = _clean(text, panels.LINE_CAP)  # what is drawn: the caret is placed on this
        line = "> " + cells.cut(shown_text, room, left=True) + "_"
        fits = cells.cell_len(shown_text) <= room
        problem = ""
        pointer = ""
        if shown.error is not None:
            position = shown.error.position
            problem = f"error: {_clean(str(shown.error), 300)}"
            if position is not None:
                pointer = f"at position {position}"
                if fits and 0 <= position <= len(text):
                    before = _clean(text[:position], panels.LINE_CAP)
                    pointer = " " * (2 + cells.cell_len(before)) + "^ " + pointer
        elif panel.note:
            problem = _clean(panel.note, 200)
        if shown.error is not None:
            counts = f"{shown.total} items in memory; nothing is applied until the line is valid"
        elif not text.strip():
            counts = f"no query: all {shown.total} items (enter applies, ctrl+u clears)"
        else:
            counts = (
                f"{shown.matching} of {shown.total} items match; "
                f"{shown.undecided} undecided (not shown)"
            )
        body = [line, problem, pointer, counts]
        pointing = ">" if panel.focus == "presets" else " "  # tab moves the keys 1-4 to the presets
        for number, name, term in panels.PRESETS:
            mark = "x" if panels.has_term(text, term) else " "
            body.append(f"{pointing} [{mark}] {number} {name}: {_clean(term, 80)}")
        body.append("session queries (up, down in the line):")
        body += [f"  {_clean(h, 200)}" for h in reversed(panel.history[-5:])]
        header = "ticket-work browse - Query (enter applies, escape cancels)"
        footer = "tab presets (1-4)  up down session queries  ctrl+u clears  enter applies"
        room_rows = max(0, height - 2)
        shown_rows = body[:room_rows]
        shown_rows += [""] * (room_rows - len(shown_rows))
        return [cells.cut(row, width) for row in [header, *shown_rows, footer]]

    # --- help -----------------------------------------------------------------------------------

    def _help_lines(self, width: int) -> list[str]:
        out: list[str] = []
        for binding in BINDINGS:
            out.append(cells.cut(binding.keys, width))
            action = binding.action + ("" if binding.available else " (not in this version)")
            out.extend("  " + piece for piece in _wrap(action, max(1, width - 2)))
        return out

    def _help(self, width: int, height: int) -> list[str]:
        page = max(1, height - 2)
        lines = self._help_lines(width)
        self.help_top = max(0, min(self.help_top, len(lines) - page))
        shown = lines[self.help_top : self.help_top + page]
        shown += [""] * (page - len(shown))
        header = "ticket-work browse - Keys (? or escape closes)"
        footer = "up down pgup pgdn home end scroll"
        return [cells.cut(line, width) for line in [header, *shown, footer]]
