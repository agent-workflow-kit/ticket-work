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
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .. import query
from ..sanitize import sanitize_text
from . import cells
from .keys import BINDINGS, binding_for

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
PR_STATES = ("open", "closed", "merged", "draft")
PR_STATE_CELLS = 7  # "unread" is the longest state shown; anything longer is cut
_WORK_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_PR_NUMBER = (
    re.compile(r"#(\d+)\s*$"),
    re.compile(r"/(?:pull|merge_requests)/(\d+)"),
    re.compile(r"(\d+)\s*$"),
)


@dataclass(frozen=True)
class Quit:
    """End the screen with exit 0. ``intent`` and ``selected`` are the result file's content
    (written only when one was asked for)."""

    intent: str
    selected: tuple[str, ...]


Effect = Quit


@dataclass(frozen=True)
class Screen:
    lines: list[str]
    cursor: int | None  # the index of the selected line, None when no row is shown selected


def _clean(value: object, limit: int = TEXT_LIMIT) -> str:
    return sanitize_text(value if isinstance(value, str) else "", limit=limit)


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
    """Greedy word wrap by cell width; a word longer than the width is cut into pieces."""
    if width <= 0:
        return []
    out: list[str] = []
    current = ""
    for word in text.split(" "):
        while cells.cell_len(word) > width:
            if current:
                out.append(current)
                current = ""
            piece = ""
            for ch in word:
                if cells.cell_len(piece + ch) > width:
                    break
                piece += ch
            if not piece:  # a character wider than the width: nothing fits
                return out
            out.append(piece)
            word = word[len(piece) :]
        joined = f"{current} {word}" if current else word
        if cells.cell_len(joined) <= width:
            current = joined
        else:
            out.append(current)
            current = word
    if current:
        out.append(current)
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

    def __post_init__(self) -> None:
        self.rows = list(self.rows)

    # --- state ----------------------------------------------------------------------------------

    @property
    def selected_id(self) -> str | None:
        if not 0 <= self.index < len(self.rows):
            return None
        return _row_id(self.rows[self.index])

    def set_rows(self, rows: Sequence[Any], now: datetime) -> None:
        """Replace the rows (a re-read): the selection stays on the same id while that item is
        listed, else moves to the nearest row and says so; marks of vanished items are dropped."""
        before = self.selected_id
        old_index = self.index
        self.rows = list(rows)
        self.now = now
        ids = {_row_id(r) for r in self.rows} - {None}
        self.marks &= ids
        if before is not None:
            for position, item in enumerate(self.rows):
                if _row_id(item) == before:
                    self.index = position
                    return
            if self.rows:
                self.status = "the selected item is no longer listed; moved to the nearest row"
        self.index = max(0, min(old_index, len(self.rows) - 1))

    # --- reducer --------------------------------------------------------------------------------

    def handle(self, key: str, size: tuple[int, int]) -> list[Effect]:
        width, height = size
        if width < MIN_WIDTH or height < MIN_HEIGHT:
            return [Quit("back", ())] if key in ("q", "ctrl+c") else []
        self.status = ""
        binding = binding_for(key)
        if binding is None:
            return []
        if key in ("q", "ctrl+q", "ctrl+c"):
            return [Quit("back", ())]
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
        elif key != "escape":
            self._move(key, self._body_rows(height))
        return []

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
        return self._list(width, height)

    def _frame(
        self, width: int, header: str, body: list[str], footer: str, status: str
    ) -> list[str]:
        lines = [header, *body, status, footer]
        return [cells.cut(line, width) for line in lines]

    def _header(self) -> str:
        parts = ["ticket-work browse", f"{len(self.rows)} items"]
        if self.marks:
            parts.append(f"{len(self.marks)} marked")
        return "  ".join(parts)

    def _footer(self) -> str:
        hints = ["q quit", "? help", "j k move", "space mark"]
        if self.has_result_file:
            hints.append("o open")
        return "  ".join(hints)

    def _columns(self, width: int) -> list[tuple[str, int]]:
        columns = [("id", ID_WIDTH), ("phase", PHASE_WIDTH), ("attn", ATTN_WIDTH)]
        if width >= PR_MIN_WIDTH:
            columns.append(("pr", PR_WIDTH))
        columns.append(("age", AGE_WIDTH))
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
        return _clean(item.get("title"))

    def _list(self, width: int, height: int) -> Screen:
        room = self._body_rows(height)  # rows below the column header
        columns = self._columns(width)
        head = "  " + " ".join(cells.fit(name, w) for name, w in columns)
        body: list[str] = [head]
        cursor: int | None = None
        status = _clean(self.status or self.warning, 300)
        if not self.rows:
            if self.query_text:
                message = f"No work items match the query: {_clean(self.query_text)}"
            else:
                message = EMPTY_STORE
            body.extend(_wrap(message, width)[:room])
        else:
            top = self._top_for(room)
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
                    cursor = len(body) + 1  # one for the header line of the frame
                body.append(text.rstrip())
            if not status:
                status = f"item {self.index + 1} of {len(self.rows)}"
        body += [""] * (room + 1 - len(body))
        lines = self._frame(width, self._header(), body[: room + 1], self._footer(), status)
        return Screen(lines, cursor)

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
