"""The query panel, its presets and the ``/`` filter of ``browse``: the pure parts, with no Textual,
no terminal and no store (docs/design/browse-tui.md, Q-6; docs/interface.md, browse, stage 5).

Everything here works on text and on rows already in memory. Nothing is read from the store and
nothing is written anywhere: the panel keeps its history in the process only (BT-5).
"""

from __future__ import annotations

import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .. import query

LINE_CAP = query.MAX_QUERY_CHARS  # the engine refuses a longer query, so the line stops here
FILTER_CAP = query.MAX_WORD  # the ``/`` filter is one literal word-sized text
# comparisons one query may spend over all the rows in memory (about a second); the engine's own
# per-row budget (``query.LIKE_BUDGET``) still applies
TOTAL_BUDGET = 1_000_000
HISTORY_CAP = 50  # session queries kept (in memory only)
PASTE_READ = 4 * LINE_CAP  # a paste is cut to this many characters before it is looked at
_DROPPED = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})  # the engine's refused categories
# the fixed presets (Q-6): the key that toggles each, its name and its term
PRESETS: tuple[tuple[str, str, str], ...] = (
    ("1", "needs attention", "needs_attention"),
    ("2", "working or in review", "phase IN ('working', 'in_review')"),
    ("3", "has pending records", "pending > 0"),
    ("4", "finished", "phase IN ('merged', 'failed', 'stopped')"),
)


def clean_input(text: str, room: int) -> str:
    """The characters of ``text`` the line accepts, at most ``room`` of them: no control, format,
    surrogate or separator character (so a paste of a newline or an escape sequence leaves only
    its printable letters, and what is shown is exactly what is parsed)."""
    out: list[str] = []
    for ch in text[:PASTE_READ]:
        if len(out) >= room:
            break
        o = ord(ch)
        if o < 0x20 or o == 0x7F or (o > 0x7F and unicodedata.category(ch) in _DROPPED):
            continue
        out.append(ch)
    return "".join(out)


@dataclass
class Line:
    """One bounded line of text edited at its end (append, backspace, clear)."""

    cap: int
    text: str = ""

    def insert(self, text: str) -> bool:
        """Append the accepted characters of ``text``; False when nothing could be added."""
        taken = clean_input(text, self.cap - len(self.text))
        self.text += taken
        return bool(taken)

    def backspace(self) -> None:
        self.text = self.text[:-1]

    def clear(self) -> None:
        self.text = ""


# --- presets: terms written into the line as text -----------------------------------------------


def _split(text: str) -> tuple[list[query.Token], int] | None:
    """The tokens of ``text`` and the offset where its ``ORDER BY`` begins (the length of the text
    without one), or None when it cannot be tokenized."""
    try:
        tokens = query.tokenize(query.check_text(text))
    except query.QueryError:
        return None
    depth = 0
    for position, token in enumerate(tokens):
        if token.kind == "(":
            depth += 1
        elif token.kind == ")":
            depth -= 1
        elif depth == 0 and token.kind == "word" and token.value == "order":
            following = tokens[position + 1]
            if following.kind == "word" and following.value == "by":
                return tokens, token.pos
    return tokens, len(text)


def _shape(tokens: Sequence[query.Token]) -> list[tuple[str, object]]:
    return [(t.kind, t.value) for t in tokens if t.kind != "end"]


def _top_level(tokens: Sequence[query.Token], stop: int) -> tuple[list[int], bool]:
    """The positions of the depth-0 ``AND`` words before ``stop`` and whether a depth-0 ``OR`` is
    there too (then the expression is one term)."""
    depth = 0
    ands: list[int] = []
    has_or = False
    for token in tokens:
        if token.pos >= stop or token.kind == "end":
            break
        if token.kind == "(":
            depth += 1
        elif token.kind == ")":
            depth -= 1
        elif depth == 0 and token.kind == "word":
            if token.value == "and":
                ands.append(token.pos)
            elif token.value == "or":
                has_or = True
    return ands, has_or


def _segments(text: str, tokens: Sequence[query.Token], stop: int) -> list[tuple[int, int]]:
    """The (start, end) offsets of the top-level terms of the expression before ``stop``; one
    segment for the whole expression when it has a top-level ``OR`` or no ``AND``."""
    expr_tokens = [t for t in tokens if t.kind != "end" and t.pos < stop]
    if not expr_tokens:
        return []
    start = expr_tokens[0].pos
    end = len(text[:stop].rstrip())
    ands, has_or = _top_level(tokens, stop)
    if has_or or not ands:
        return [(start, end)]
    segments: list[tuple[int, int]] = []
    previous = start
    for position in ands:
        segments.append((previous, len(text[:position].rstrip())))
        following = next((t for t in expr_tokens if t.pos > position), None)
        previous = end if following is None else following.pos  # a trailing AND: an empty term
    segments.append((previous, end))
    return segments


def _tokens_in(tokens: Sequence[query.Token], start: int, end: int) -> list[query.Token]:
    return [t for t in tokens if t.kind != "end" and start <= t.pos < end]


def _term_shape(term: str) -> list[tuple[str, object]]:
    return _shape(query.tokenize(term))


def has_term(text: str, term: str) -> bool:
    """Whether ``term`` is one of the top-level ``AND`` terms of ``text`` (compared as tokens, so
    case and spacing do not matter)."""
    split = _split(text)
    if split is None:
        return False
    tokens, stop = split
    wanted = _term_shape(term)
    return any(_shape(_tokens_in(tokens, a, b)) == wanted for a, b in _segments(text, tokens, stop))


def _remove_first(text: str, tokens: Sequence[query.Token], stop: int, term: str) -> str | None:
    """``text`` without the first top-level term equal to ``term`` (and its ``AND``), or None when
    there is none."""
    segments = _segments(text, tokens, stop)
    wanted = _term_shape(term)
    tail = text[stop:] if stop < len(text) else ""
    for number, (a, b) in enumerate(segments):
        if _shape(_tokens_in(tokens, a, b)) != wanted:
            continue
        if number > 0:
            head = text[: segments[number - 1][1]]
            rest = text[b:stop]
        elif len(segments) > 1:
            head = text[:a]
            rest = text[segments[1][0] : stop]
        else:
            head, rest = "", ""
        expr = (head.rstrip() + " " + rest.lstrip()).strip()
        return _join(expr, tail)
    return None


def toggle_term(text: str, term: str) -> str | None:
    """``text`` with ``term`` added (``AND``, before any ``ORDER BY``) or, when it is already a
    top-level term, removed (every copy of it) together with its ``AND``. None when the result
    would not fit the line. A text that cannot be tokenized only gets the term appended."""
    split = _split(text)
    if split is None:
        added = f"{text.rstrip()} AND {term}" if text.strip() else term
        return added if len(added) <= LINE_CAP else None
    tokens, stop = split
    if has_term(text, term):
        out: str | None = text
        while out is not None and has_term(out, term):  # every removal shortens the text
            inner = _split(out)
            if inner is None:
                break
            out = _remove_first(out, inner[0], inner[1], term)
        return out
    segments = _segments(text, tokens, stop)
    tail = text[stop:] if stop < len(text) else ""
    if not segments:
        return _join(term, tail)
    expr = text[segments[0][0] : stop].rstrip()
    _, has_or = _top_level(tokens, stop)
    if has_or:
        expr = f"({expr})"
    return _join(f"{expr} AND {term}", tail)


def _join(expr: str, tail: str) -> str | None:
    out = (expr + " " + tail.lstrip() if tail else expr).strip()
    return out if len(out) <= LINE_CAP else None


# --- previews and selection ---------------------------------------------------------------------


@dataclass(frozen=True)
class Preview:
    """What a line would do to the rows in memory: ``matching`` rows are true, ``undecided`` rows
    unknown (they are not shown), out of ``total``; or the error that stops it."""

    matching: int = 0
    undecided: int = 0
    total: int = 0
    error: query.QueryError | None = None
    parsed: query.Query | None = None


class _Meter:
    """The work spent evaluating one query over many rows. The engine caps one row; this caps the
    sum, so a big list cannot hold the screen's thread (the steps counted are deterministic)."""

    def __init__(self) -> None:
        self.used = 0

    def evaluate(self, parsed: query.Query, row: Mapping[str, Any], now: datetime) -> query.Tri:
        budget = query.Budget()
        try:
            return query.evaluate(parsed, row, now, budget)
        finally:
            self.used += budget.used
            if self.used > TOTAL_BUDGET:
                query.fail(
                    f"the query is too expensive to evaluate over this many work items "
                    f"(over {TOTAL_BUDGET} comparisons in all)",
                    None,
                    "too_expensive",
                )


def preview(text: str, rows: Sequence[Any], now: datetime) -> Preview:
    """Parse ``text`` and count its matches over ``rows``. Never raises: a refused or too costly
    query is the ``error`` (and ``too_expensive`` is only found by evaluating)."""
    try:
        parsed = query.parse(text) if text.strip() else None
    except query.QueryError as exc:
        return Preview(total=len(rows), error=exc)
    matching = undecided = 0
    meter = _Meter()
    try:
        for row in rows:
            if parsed is None:
                matching += 1
                continue
            result = meter.evaluate(parsed, row if isinstance(row, Mapping) else {}, now)
            if result is True:
                matching += 1
            elif result is None:
                undecided += 1
    except query.QueryError as exc:
        return Preview(total=len(rows), error=exc)
    return Preview(matching, undecided, len(rows), None, parsed)


def filter_matches(row: object, needle: str) -> bool:
    """The ``/`` filter: a literal, ASCII-case-insensitive substring of ``id``, ``title`` or one
    of the ``labels`` (each cut at the engine's compared length). Only the empty filter matches
    all (a space is a space)."""
    if not needle:
        return True
    wanted = query.ascii_lower(needle)
    if not isinstance(row, Mapping):
        return False
    values: list[object] = [row.get("id"), row.get("title")]
    labels = row.get("labels")
    if isinstance(labels, list):
        values.extend(labels)
    return any(
        isinstance(v, str) and wanted in query.ascii_lower(v[: query.COMPARED_CHARS])
        for v in values
    )


def select_rows(
    universe: Sequence[Any], parsed: query.Query | None, needle: str, now: datetime
) -> list[Any]:
    """The rows to show: those the query keeps (in its order), then those the filter keeps.
    Raises ``query.QueryError`` (``too_expensive``) when the query costs too much on a row."""
    rows: list[Any] = list(universe)
    if parsed is not None:
        meter = _Meter()
        kept = [
            r for r in rows if isinstance(r, Mapping) and meter.evaluate(parsed, r, now) is True
        ]
        rows = query.sort_rows(kept, parsed, now)
    if needle:
        rows = [r for r in rows if filter_matches(r, needle)]
    return rows


# --- the panel's state --------------------------------------------------------------------------


@dataclass
class Panel:
    """The open query panel: the line, which part has the keys (``line`` or ``presets``), the
    counts of the line as typed and the session queries."""

    line: Line
    history: list[str]
    focus: str = "line"
    note: str = ""
    recall: int | None = None  # the history entry the line shows, counted from the newest
    shown: Preview = field(default_factory=Preview)

    def recompute(self, rows: Sequence[Any], now: datetime) -> None:
        self.shown = preview(self.line.text, rows, now)

    def step_history(self, older: bool) -> bool:
        """Up (``older``) and down walk the session queries; True when the line changed."""
        if not self.history:
            return False
        if older:
            position = 0 if self.recall is None else min(self.recall + 1, len(self.history) - 1)
        elif self.recall is None:
            return False
        else:
            position = self.recall - 1
        if position < 0:
            self.recall = None
            self.line.text = ""
            return True
        self.recall = position
        self.line.text = self.history[-1 - position]
        return True


def remember(history: list[str], text: str) -> None:
    """Add an applied query to the session list (newest last, no repeats, bounded)."""
    if not text.strip():
        return
    if text in history:
        history.remove(text)
    history.append(text)
    del history[:-HISTORY_CAP]
