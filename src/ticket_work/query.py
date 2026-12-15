"""The query language of ``list --query`` (docs/interface.md, list and show; the design in
docs/design/browse-tui.md, Query language).

One engine, no store access and no Textual: it parses text and evaluates it over work summaries
(the rows of ``list --json``). The grammar is ticket-queue's documented one, implemented again
here (no sibling import) and held to it by the conformance vectors in
``tests/sibling_queries/ticket-queue/``.

The query is untrusted text. The lexer and the parser are hand written, total (they raise only
``QueryError``, never anything else, on any input), linear in the bounded input, and never build
a regular expression or call ``eval``. ``LIKE`` is an iterative matcher whose steps are counted
against a per-row budget. Every error names a 0-based character offset where one applies and
quotes at most a short sanitized snippet of the input.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any, Literal, NoReturn

from . import durations

MAX_QUERY_CHARS = 1000
MAX_WORD = 200  # an unquoted word, or the text of a string literal
MAX_NUMBER_DIGITS = 18
MAX_DURATION_DIGITS = 6
MAX_NESTING = 20
MAX_CONDITIONS = 50
MAX_IN_LIST = 50
MAX_LIKE_PATTERN = 64
MAX_LIKE_PERCENT = 4
MAX_ORDER_KEYS = 8
LIKE_BUDGET = 100_000  # character comparisons per row, summed over its LIKE conditions
COMPARED_CHARS = 512  # only the first 512 characters of a text are compared or sorted

_ALPHA = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_")
_DIGITS = frozenset("0123456789")
_WORD_CHARS = _ALPHA | _DIGITS
_FORBIDDEN = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})
_UNITS = ("w", "d", "h", "m")  # the order a duration must use them in
_KEYWORDS = frozenset(
    {"and", "or", "not", "in", "is", "null", "like", "order", "by", "asc", "desc", "me"}
    | {"true", "false"}
)


class QueryError(Exception):
    """A refused query: ``reason`` is ``bad_query``, ``unknown_field``, ``order_by_not_allowed``
    or ``too_expensive``; ``position`` is a 0-based character offset where one applies."""

    def __init__(self, reason: str, message: str, position: int | None = None) -> None:
        super().__init__(message)
        self.reason = reason
        self.position = position


def fail(message: str, pos: int | None = None, reason: str = "bad_query") -> NoReturn:
    raise QueryError(reason, message, pos)


def snippet(text: str, limit: int = 20) -> str:
    """The first ``limit`` characters, printable ASCII as is and every other one as ``<U+XXXX>``."""
    return "".join(ch if " " <= ch <= "~" else f"<U+{ord(ch):04X}>" for ch in text[:limit])


# --- lexer ----------------------------------------------------------------------------------------

Kind = Literal["word", "string", "number", "duration", "(", ")", ",", "op", "end"]


@dataclass(frozen=True, slots=True)
class Token:
    kind: Kind
    value: str | Decimal | timedelta
    pos: int


def check_text(text: object) -> str:
    """Refuse a non-string, an over-long text and any control, format, surrogate or separator
    character (tab, CR and LF included: one query is one line of spaces)."""
    if not isinstance(text, str):
        fail("the query must be text")
    if len(text) > MAX_QUERY_CHARS:
        fail(f"the query is longer than {MAX_QUERY_CHARS} characters", MAX_QUERY_CHARS)
    for i, ch in enumerate(text):
        o = ord(ch)
        if o < 0x20 or o == 0x7F or (o > 0x7F and unicodedata.category(ch) in _FORBIDDEN):
            fail(f"control or invisible character U+{o:04X} at position {i}", i)
    return text


def tokenize(text: str) -> list[Token]:
    """Tokens of text that ``check_text`` accepted."""
    out: list[Token] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == " ":
            i += 1
        elif ch in _ALPHA:
            j = i + 1
            while j < n and text[j] in _WORD_CHARS:
                j += 1
            if j - i > MAX_WORD:
                fail(f"a word is longer than {MAX_WORD} characters", i)
            out.append(Token("word", text[i:j].lower(), i))
            i = j
        elif ch == "'":
            i = _string(text, i, out)
        elif ch in _DIGITS or (ch == "-" and i + 1 < n and text[i + 1] in _DIGITS):
            i = _number(text, i, out)
        elif ch in "(),":
            out.append(Token(ch, ch, i))  # type: ignore[arg-type]
            i += 1
        elif ch == "=":
            out.append(Token("op", "=", i))
            i += 1
        elif ch == "!" and text[i + 1 : i + 2] == "=":
            out.append(Token("op", "!=", i))
            i += 2
        elif ch in "<>":
            two = text[i : i + 2]
            if two in ("<=", ">=", "<>"):
                out.append(Token("op", "!=" if two == "<>" else two, i))
                i += 2
            else:
                out.append(Token("op", ch, i))
                i += 1
        else:
            fail(f"unexpected character '{snippet(ch)}' at position {i}", i)
    out.append(Token("end", "", n))
    return out


def _string(text: str, start: int, out: list[Token]) -> int:
    n = len(text)
    parts: list[str] = []
    i = start + 1
    while True:
        if i >= n:
            fail(f"unterminated string starting at position {start}", start)
        ch = text[i]
        if ch == "'":
            if text[i + 1 : i + 2] == "'":
                parts.append("'")
                i += 2
            else:
                i += 1
                break
        else:
            parts.append(ch)
            i += 1
        if len(parts) > MAX_WORD:
            fail(f"a string is longer than {MAX_WORD} characters", start)
    out.append(Token("string", "".join(parts), start))
    return i


def _digits(text: str, i: int, cap: int, start: int) -> int:
    j = i
    while j < len(text) and text[j] in _DIGITS:
        j += 1
        if j - i > cap:
            fail(f"a number has more than {cap} digits", start)
    return j


def _is_duration(text: str, i: int) -> bool:
    j = i
    while j < len(text) and text[j] in _DIGITS:
        j += 1
    return j < len(text) and text[j] in _UNITS


def _number(text: str, start: int, out: list[Token]) -> int:
    n = len(text)
    i = start + 1 if text[start] == "-" else start
    cap = MAX_DURATION_DIGITS if _is_duration(text, i) else MAX_NUMBER_DIGITS
    j = _digits(text, i, cap, start)
    if j < n and text[j] in _UNITS:
        return _duration(text, i, text[start] == "-", start, out)
    if j + 1 < n and text[j] == "." and text[j + 1] in _DIGITS:
        end = _digits(text, j + 1, MAX_NUMBER_DIGITS, start)
    else:
        end = j
    if end < n and (text[end] in _WORD_CHARS or text[end] == "."):
        fail(f"malformed number at position {start}", start)
    out.append(Token("number", Decimal(text[start:end]), start))
    return end


def _duration(text: str, i: int, negative: bool, start: int, out: list[Token]) -> int:
    n = len(text)
    last = -1
    total = timedelta(0)
    while True:
        j = _digits(text, i, MAX_DURATION_DIGITS, start)
        if j == i or j >= n or text[j] not in _UNITS:
            fail(f"malformed duration at position {start}", start)
        unit = _UNITS.index(text[j])
        if unit <= last:
            fail(
                f"duration terms must be w, d, h, m, each at most once, in that order "
                f"(position {start})",
                start,
            )
        last = unit
        amount = int(text[i:j])
        total += (
            timedelta(weeks=amount),
            timedelta(days=amount),
            timedelta(hours=amount),
            timedelta(minutes=amount),
        )[unit]
        i = j + 1
        if i < n and text[i] in _DIGITS:
            continue
        break
    if i < n and (text[i] in _WORD_CHARS or text[i] == "."):
        fail(f"malformed duration at position {start}", start)
    out.append(Token("duration", -total if negative else total, start))
    return i


# --- fields ---------------------------------------------------------------------------------------


class FieldKind(Enum):
    TEXT = "text"
    SET = "set"  # a collection of text
    FREE_TEXT = "free text"  # ``text``: LIKE only
    NUMBER = "number"
    DURATION = "duration"
    BOOL = "boolean"


@dataclass(frozen=True, slots=True)
class Field:
    name: str
    kind: FieldKind
    orderable: bool = True  # ORDER BY takes scalar fields only


def _fields() -> dict[str, Field]:
    table: list[Field] = []
    for name in (
        "id",
        "key",
        "site",
        "board",
        "phase",
        "title",
        "repo",
        "branch",
        "job",
        "agent",
        "merge_wait",
    ):
        table.append(Field(name, FieldKind.TEXT))
    for name in ("attention", "labels", "pr", "pr_state"):
        table.append(Field(name, FieldKind.SET, orderable=False))
    table.append(Field("text", FieldKind.FREE_TEXT, orderable=False))
    table += [Field(name, FieldKind.NUMBER) for name in ("pending", "prs")]
    table += [Field(name, FieldKind.DURATION) for name in ("age", "updated")]
    table += [Field(name, FieldKind.BOOL) for name in ("needs_attention", "foreground")]
    return {f.name: f for f in table}


FIELDS: dict[str, Field] = _fields()
TEXT_FIELD_SOURCES = ("title", "id", "labels")  # what ``text`` is evaluated over


# --- AST ------------------------------------------------------------------------------------------

Value = str | Decimal | timedelta | bool
Op = Literal["=", "!=", "<", "<=", ">", ">="]
LikeToken = tuple[Literal["lit", "one", "many"], str]

_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def ascii_lower(text: str) -> str:
    """Fold ASCII letters only (the Kelvin sign, dotted I and the like stay as they are)."""
    return text.translate(_LOWER)


@dataclass(frozen=True, slots=True)
class Cmp:
    field: str
    op: Op
    value: Value


@dataclass(frozen=True, slots=True)
class In:
    field: str
    values: tuple[Value, ...]
    negated: bool = False


@dataclass(frozen=True, slots=True)
class IsNull:
    field: str
    negated: bool = False


@dataclass(frozen=True, slots=True)
class Like:
    field: str
    pattern: str
    tokens: tuple[LikeToken, ...]
    negated: bool = False


@dataclass(frozen=True, slots=True)
class BoolField:
    field: str


@dataclass(frozen=True, slots=True)
class Not:
    item: Node


@dataclass(frozen=True, slots=True)
class And:
    items: tuple[Node, ...]


@dataclass(frozen=True, slots=True)
class Or:
    items: tuple[Node, ...]


Node = Cmp | In | IsNull | Like | BoolField | Not | And | Or


@dataclass(frozen=True, slots=True)
class OrderKey:
    field: str
    desc: bool = False


@dataclass(frozen=True, slots=True)
class Query:
    """``where`` None matches every row; ``order_by`` empty means the default order."""

    where: Node | None
    order_by: tuple[OrderKey, ...] = ()


def compile_like(pattern: str) -> tuple[LikeToken, ...]:
    """Compile a LIKE pattern (``%``, ``_``, ``\\`` escape); ValueError when malformed."""
    out: list[LikeToken] = []
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            if i + 1 >= n or pattern[i + 1] not in "%_\\":
                raise ValueError("a backslash in a LIKE pattern must escape %, _ or a backslash")
            out.append(("lit", pattern[i + 1]))
            i += 2
            continue
        if ch == "%":
            out.append(("many", "%"))
        elif ch == "_":
            out.append(("one", "_"))
        else:
            out.append(("lit", ascii_lower(ch)))
        i += 1
    return tuple(out)


# --- parser ---------------------------------------------------------------------------------------


def parse(text: object) -> Query:
    """Parse query text. Raises ``QueryError`` and nothing else, for any input."""
    return _Parser(tokenize(check_text(text))).query()


class _Parser:
    def __init__(self, tokens: list[Token]) -> None:
        self.toks = tokens
        self.i = 0
        self.depth = 0
        self.conditions = 0

    @property
    def tok(self) -> Token:
        return self.toks[self.i]

    def advance(self) -> Token:
        t = self.toks[self.i]
        if t.kind != "end":
            self.i += 1
        return t

    def is_word(self, *words: str) -> bool:
        return self.tok.kind == "word" and self.tok.value in words

    def expect_word(self, word: str) -> None:
        if not self.is_word(word):
            self.unexpected(f"expected {word.upper()}")
        self.advance()

    def unexpected(self, expected: str) -> NoReturn:
        t = self.tok
        if t.kind == "end":
            fail(f"{expected}, found the end of the query", t.pos)
        shown = snippet(str(t.value)) if t.kind in ("word", "op") else t.kind
        fail(f"{expected}, found '{shown}' at position {t.pos}", t.pos)

    def query(self) -> Query:
        where: Node | None = None
        if self.tok.kind != "end" and not self.is_word("order"):
            where = self.or_expr()
        order_by: tuple[OrderKey, ...] = ()
        if self.is_word("order"):
            order_by = self.order_by()
        if self.tok.kind != "end":
            self.unexpected("expected AND, OR or the end of the query")
        return Query(where, order_by)

    def order_by(self) -> tuple[OrderKey, ...]:
        self.advance()
        self.expect_word("by")
        keys: list[OrderKey] = []
        while True:
            t = self.tok
            if t.kind != "word":
                self.unexpected("expected a sort key")
            name = str(t.value)
            field = FIELDS.get(name)
            if field is None:
                if name in _KEYWORDS:
                    self.unexpected("expected a sort key")
                fail(f"'{snippet(name)}' is not a field (position {t.pos})", t.pos, "unknown_field")
            if len(keys) >= MAX_ORDER_KEYS:
                fail(f"ORDER BY takes at most {MAX_ORDER_KEYS} keys", t.pos)
            if not field.orderable:
                fail(
                    f"ORDER BY cannot sort by '{field.name}' (position {t.pos})",
                    t.pos,
                    "order_by_not_allowed",
                )
            if any(k.field == name for k in keys):
                fail(f"ORDER BY names '{name}' twice", t.pos)
            self.advance()
            desc = False
            if self.is_word("asc", "desc"):
                desc = self.advance().value == "desc"
            keys.append(OrderKey(name, desc))
            if self.tok.kind != ",":
                return tuple(keys)
            self.advance()

    def or_expr(self) -> Node:
        items = [self.and_expr()]
        while self.is_word("or"):
            self.advance()
            items.append(self.and_expr())
        return items[0] if len(items) == 1 else Or(tuple(items))

    def and_expr(self) -> Node:
        items = [self.factor()]
        while self.is_word("and"):
            self.advance()
            items.append(self.factor())
        return items[0] if len(items) == 1 else And(tuple(items))

    def enter(self) -> None:
        self.depth += 1
        if self.depth > MAX_NESTING:
            fail(f"nesting is deeper than {MAX_NESTING}", self.tok.pos)

    def factor(self) -> Node:
        t = self.tok
        if t.kind == "word" and t.value == "not":
            self.advance()
            self.enter()
            node = Not(self.factor())
            self.depth -= 1
            return node
        if t.kind == "(":
            self.advance()
            self.enter()
            node = self.or_expr()
            if self.tok.kind != ")":
                self.unexpected("expected ')'")
            self.advance()
            self.depth -= 1
            return node
        return self.condition()

    def count(self, pos: int) -> None:
        self.conditions += 1
        if self.conditions > MAX_CONDITIONS:
            fail(f"more than {MAX_CONDITIONS} conditions", pos)

    def condition(self) -> Node:
        t = self.tok
        if t.kind != "word":
            self.unexpected("expected a field")
        name = str(t.value)
        field = FIELDS.get(name)
        if field is None:
            if name in _KEYWORDS:
                self.unexpected("expected a field")
            fail(f"'{snippet(name)}' is not a field (position {t.pos})", t.pos, "unknown_field")
        self.count(t.pos)
        self.advance()
        nxt = self.tok
        if nxt.kind == "op":
            return self.compare(field)
        if nxt.kind == "word":
            if nxt.value == "in":
                self.advance()
                return self.in_list(field, False, nxt.pos)
            if nxt.value == "like":
                self.advance()
                return self.like(field, False, nxt.pos)
            if nxt.value == "is":
                self.advance()
                return self.is_null(field, nxt.pos)
            if nxt.value == "not":
                self.advance()
                if self.is_word("in"):
                    self.advance()
                    return self.in_list(field, True, nxt.pos)
                if self.is_word("like"):
                    self.advance()
                    return self.like(field, True, nxt.pos)
                self.unexpected("expected IN or LIKE after NOT")
        if field.kind is FieldKind.BOOL:
            return BoolField(field.name)
        self.unexpected(f"expected an operator after '{field.name}'")

    def compare(self, field: Field) -> Node:
        op: Op = self.advance().value  # type: ignore[assignment]
        value, vpos = self.value()
        self.check_value(field, value, vpos, relational=op not in ("=", "!="))
        if field.kind is FieldKind.BOOL:
            assert isinstance(value, bool)
            node: Node = BoolField(field.name)
            return node if value == (op == "=") else Not(node)
        return Cmp(field.name, op, value)

    def value(self) -> tuple[Value, int]:
        t = self.advance()
        if t.kind in ("string", "number", "duration"):
            assert isinstance(t.value, str | Decimal | timedelta)
            return t.value, t.pos
        if t.kind == "word":
            if t.value in ("true", "false"):
                return t.value == "true", t.pos
            fail(
                f"expected a value, found the word '{snippet(str(t.value))}' at position {t.pos}",
                t.pos,
            )
        if t.kind == "end":
            fail("expected a value, found the end of the query", t.pos)
        fail(f"expected a value at position {t.pos}", t.pos)

    def check_value(self, field: Field, value: Value, pos: int, *, relational: bool) -> None:
        kind = field.kind
        if kind is FieldKind.FREE_TEXT:
            fail("the field 'text' supports only LIKE", pos)
        if relational and kind not in (FieldKind.NUMBER, FieldKind.DURATION):
            fail(f"'{field.name}' cannot be compared with <, <=, > or >=", pos)
        if kind in (FieldKind.TEXT, FieldKind.SET):
            ok = isinstance(value, str)
        elif kind is FieldKind.NUMBER:
            ok = isinstance(value, Decimal)
        elif kind is FieldKind.DURATION:
            if isinstance(value, Decimal):
                fail(
                    f"a number cannot be compared with the duration '{field.name}'; "
                    "add a unit such as 7d",
                    pos,
                )
            ok = isinstance(value, timedelta)
        else:
            ok = isinstance(value, bool)
        if not ok:
            fail(f"the value does not fit the {kind.value} field '{field.name}'", pos)

    def in_list(self, field: Field, negated: bool, pos: int) -> Node:
        if field.kind in (FieldKind.BOOL, FieldKind.FREE_TEXT):
            fail(f"'{field.name}' does not support IN", pos)
        if self.tok.kind != "(":
            self.unexpected("expected '(' after IN")
        self.advance()
        values: list[Value] = []
        while True:
            value, vpos = self.value()
            self.check_value(field, value, vpos, relational=False)
            values.append(value)
            if len(values) > MAX_IN_LIST:
                fail(f"an IN list holds at most {MAX_IN_LIST} entries", vpos)
            if self.tok.kind == ",":
                self.advance()
                continue
            break
        if self.tok.kind != ")":
            self.unexpected("expected ',' or ')'")
        self.advance()
        return In(field.name, tuple(values), negated)

    def like(self, field: Field, negated: bool, pos: int) -> Node:
        if field.kind in (FieldKind.NUMBER, FieldKind.DURATION, FieldKind.BOOL):
            fail(f"'{field.name}' does not support LIKE", pos)
        t = self.advance()
        if t.kind != "string":
            fail(f"LIKE needs a quoted pattern at position {t.pos}", t.pos)
        pattern = str(t.value)
        if len(pattern) > MAX_LIKE_PATTERN:
            fail(f"a LIKE pattern is longer than {MAX_LIKE_PATTERN} characters", t.pos)
        try:
            tokens = compile_like(pattern)
        except ValueError as exc:
            fail(f"{exc} (position {t.pos})", t.pos)
        if sum(1 for kind, _ in tokens if kind == "many") > MAX_LIKE_PERCENT:
            fail(f"a LIKE pattern holds at most {MAX_LIKE_PERCENT} '%'", t.pos)
        return Like(field.name, pattern, tokens, negated)

    def is_null(self, field: Field, pos: int) -> Node:
        if field.kind is FieldKind.FREE_TEXT:
            fail(f"'{field.name}' does not support IS NULL", pos)
        negated = False
        if self.is_word("not"):
            self.advance()
            negated = True
        self.expect_word("null")
        return IsNull(field.name, negated)


# --- the row: what a field holds for one work summary --------------------------------------------


class _Unknown:
    __slots__ = ()

    def __repr__(self) -> str:
        return "UNKNOWN"


UNKNOWN = _Unknown()


def parse_ts(value: object) -> datetime | None:
    """A store timestamp as an aware datetime, or None when it is not one."""
    if not durations.is_ts(value):
        return None
    assert isinstance(value, str)
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None


class RowFields:
    """The fields of one summary row (``Mapping``). A member the row lacks or holds with a shape
    this version does not know is UNKNOWN (so a condition on it is unknown); a known absence
    (a null job, an empty set) is ``None`` or an empty collection."""

    def __init__(self, row: Mapping[str, Any], now: datetime) -> None:
        self.row = row
        self.now = now

    def get(self, name: str) -> object:
        field = FIELDS[name]
        if field.kind is FieldKind.TEXT:
            return self._text(name)
        if field.kind is FieldKind.SET:
            return self._set(name)
        if field.kind is FieldKind.NUMBER:
            member = self.row.get("pending" if name == "pending" else "prs", UNKNOWN)
            return len(member) if isinstance(member, list) else UNKNOWN
        if field.kind is FieldKind.DURATION:
            moment = self.stamp(name)
            return UNKNOWN if moment is None else self.now - moment
        return self._bool(name)

    def stamp(self, name: str) -> datetime | None:
        """The ``created`` (for ``age``) or ``updated`` time, None when unreadable."""
        return parse_ts(self.row.get("created" if name == "age" else "updated"))

    def _text(self, name: str) -> object:
        if name in ("job", "agent"):
            member = self.row.get(name, UNKNOWN)
            if member is None:
                return None
            status = member.get("status") if isinstance(member, dict) else UNKNOWN
            return status if isinstance(status, str) else UNKNOWN
        value = self.row.get(name, UNKNOWN)
        if value is None and name in ("merge_wait", "repo", "branch"):
            return None
        return value if isinstance(value, str) else UNKNOWN

    def _set(self, name: str) -> object:
        if name == "pr" or name == "pr_state":
            prs = self.row.get("prs", UNKNOWN)
            if not isinstance(prs, list) or not all(isinstance(p, dict) for p in prs):
                return UNKNOWN
            if name == "pr":
                refs = [p.get("pr") for p in prs]
                return tuple(refs) if all(isinstance(r, str) for r in refs) else UNKNOWN
            states: list[str] = []
            for entry in prs:
                if entry.get("counts") is not True:
                    continue
                state = entry.get("pr_state")
                if not isinstance(state, str):
                    return UNKNOWN  # the first read of a counting link has not happened
                states.append(state)
            return tuple(states)
        member = self.row.get(name, UNKNOWN)
        if isinstance(member, list) and all(isinstance(x, str) for x in member):
            return tuple(member)
        return UNKNOWN

    def _bool(self, name: str) -> object:
        if name == "needs_attention":
            value = self.row.get(name, UNKNOWN)
            return value if isinstance(value, bool) else UNKNOWN
        job = self.row.get("job", UNKNOWN)
        if job is None:
            return False
        if isinstance(job, dict) and isinstance(job.get("foreground"), bool):
            return job["foreground"]
        return UNKNOWN


# --- evaluation -----------------------------------------------------------------------------------

Tri = bool | None


class Budget:
    """Counts LIKE comparison steps for one row; ``used`` never exceeds ``limit``."""

    def __init__(self, limit: int = LIKE_BUDGET) -> None:
        self.limit = limit
        self.used = 0

    def spend(self, n: int = 1) -> None:
        if self.used + n > self.limit:
            fail(
                f"the query is too expensive to evaluate (over {self.limit} comparisons for one "
                "work item)",
                None,
                "too_expensive",
            )
        self.used += n


def like_match(text: str, tokens: tuple[LikeToken, ...], budget: Budget) -> bool:
    """Whole-string match of ``text`` (already ASCII-lowercased) against compiled tokens.
    Iterative, with backtracking only to the last ``%``; each loop step is one comparison, except
    that a pattern whose rest is only ``%`` matches at once and costs nothing."""
    text = text[:COMPARED_CHARS]
    n, m = len(text), len(tokens)
    tail = m  # tokens[tail:] are all "many": a trailing run of '%'
    while tail > 0 and tokens[tail - 1][0] == "many":
        tail -= 1
    i = j = 0
    star = -1
    mark = 0
    while i < n:
        if tail < m and j >= tail:
            return True
        budget.spend()
        if j < m and tokens[j][0] == "many":
            star = j
            mark = i
            j += 1
        elif j < m and (tokens[j][0] == "one" or tokens[j][1] == text[i]):
            i += 1
            j += 1
        elif star >= 0:
            j = star + 1
            mark += 1
            i = mark
        else:
            return False
    while j < m and tokens[j][0] == "many":
        j += 1
    return j == m


def _not(value: Tri) -> Tri:
    return None if value is None else not value


_RELATIONAL: dict[str, Callable[[Any, Any], bool]] = {
    "<": lambda a, b: a < b,
    "<=": lambda a, b: a <= b,
    ">": lambda a, b: a > b,
    ">=": lambda a, b: a >= b,
}


class _Eval:
    def __init__(self, fields: RowFields, budget: Budget) -> None:
        self.fields = fields
        self.budget = budget

    def run(self, node: Node) -> Tri:
        if isinstance(node, And):
            result: Tri = True
            for item in node.items:
                value = self.run(item)
                if value is False:
                    return False
                if value is None:
                    result = None
            return result
        if isinstance(node, Or):
            result = False
            for item in node.items:
                value = self.run(item)
                if value is True:
                    return True
                if value is None:
                    result = None
            return result
        if isinstance(node, Not):
            return _not(self.run(node.item))
        if isinstance(node, BoolField):
            value = self.fields.get(node.field)
            return None if value is UNKNOWN else bool(value)
        if isinstance(node, Cmp):
            return self.cmp(node)
        if isinstance(node, In):
            found = self.in_list(node)
            return _not(found) if node.negated else found
        if isinstance(node, IsNull):
            if FIELDS[node.field].kind is FieldKind.BOOL:
                null = self.fields.get(node.field) is UNKNOWN
            else:
                vals = self.vals(node.field)
                null = vals is None or len(vals) == 0
            return not null if node.negated else null
        return self.like(node)

    def vals(self, name: str) -> tuple[object, ...] | None:
        """The present values of a field, normalised: lowered text cut at 512 characters,
        numbers, durations. Empty is known absent, None is unknown."""
        raw = self.fields.get(name)
        if raw is UNKNOWN:
            return None
        kind = FIELDS[name].kind
        if kind is FieldKind.SET:
            assert isinstance(raw, tuple)
            return tuple(ascii_lower(x[:COMPARED_CHARS]) for x in raw)
        if raw is None:
            return ()
        if kind is FieldKind.TEXT:
            assert isinstance(raw, str)
            return (ascii_lower(raw[:COMPARED_CHARS]),)
        return (raw,)

    def eq(self, name: str, literal: Value) -> Tri:
        vals = self.vals(name)
        if vals is None:
            return None
        if isinstance(literal, str):
            literal = ascii_lower(literal[:COMPARED_CHARS])
        return any(v == literal for v in vals)

    def cmp(self, node: Cmp) -> Tri:
        if node.op == "!=":
            return _not(self.eq(node.field, node.value))
        if node.op == "=":
            return self.eq(node.field, node.value)
        vals = self.vals(node.field)
        if vals is None:
            return None
        if not vals:
            return False
        return _RELATIONAL[node.op](vals[0], node.value)

    def in_list(self, node: In) -> Tri:
        result: Tri = False
        for literal in node.values:
            value = self.eq(node.field, literal)
            if value is True:
                return True
            if value is None:
                result = None
        return result

    def like(self, node: Like) -> Tri:
        names = TEXT_FIELD_SOURCES if node.field == "text" else (node.field,)
        unknown = False
        found = False
        for name in names:
            vals = self.vals(name)
            if vals is None:
                unknown = True
                continue
            for value in vals:
                assert isinstance(value, str)
                if like_match(value, node.tokens, self.budget):
                    found = True
                    break
            if found:
                break
        result: Tri = True if found else (None if unknown else False)
        return _not(result) if node.negated else result


def evaluate(
    query: Query | Node, row: Mapping[str, Any], now: datetime, budget: Budget | None = None
) -> Tri:
    """The three-valued result for one summary row; a fresh budget per call unless one is given.
    ``too_expensive`` is a ``QueryError``."""
    node = query.where if isinstance(query, Query) else query
    if node is None:
        return True
    return _Eval(RowFields(row, now), budget or Budget()).run(node)


def matches(query: Query | Node, row: Mapping[str, Any], now: datetime) -> bool:
    """True only when the query is true (unknown and false are both dropped)."""
    return evaluate(query, row, now) is True


# --- order ----------------------------------------------------------------------------------------

DEFAULT_ORDER: tuple[OrderKey, ...] = (OrderKey("updated", desc=True),)


def ident_key(site: str, key: str) -> tuple[str, str, int, str]:
    """(site, project, number, key): the key splits at its last '-' into a project and a number
    (A-2 before A-10); a key without a numeric suffix sorts by the whole key."""
    project, sep, number = key.rpartition("-")
    if sep and len(number) <= 18 and number.isascii() and number.isdigit():
        return (site, project, int(number), key)
    return (site, key, -1, key)


def _sort_value(fields: RowFields, name: str) -> object | None:
    """The sort value of one key, or None when the row has none (absent or unknown). ``age`` and
    ``updated`` sort on the underlying timestamps (BT-18), so ASC is oldest first."""
    kind = FIELDS[name].kind
    if kind is FieldKind.DURATION:
        return fields.stamp(name)
    raw = fields.get(name)
    if raw is UNKNOWN or raw is None:
        return None
    if kind is FieldKind.TEXT:
        assert isinstance(raw, str)
        return ascii_lower(raw[:COMPARED_CHARS])
    return int(raw) if isinstance(raw, bool) else raw


def _sort_key(value: object | None, desc: bool) -> tuple[int, Any]:
    if value is None:
        return (0 if desc else 1, 0)  # reversed with the sort, so the empty ones stay last
    return (1 if desc else 0, value)


def sort_rows[T: Mapping[str, Any]](rows: Iterable[T], query: Query, now: datetime) -> list[T]:
    """The rows in the query's order (the default order without ORDER BY), ties on
    (site, key by project then number), so the result never depends on the input order."""
    items = list(rows)
    keys = query.order_by or DEFAULT_ORDER
    fields = [RowFields(row, now) for row in items]
    values = [[_sort_value(f, k.field) for k in keys] for f in fields]
    idents = [
        ident_key(
            row["site"] if isinstance(row.get("site"), str) else "",
            row["key"] if isinstance(row.get("key"), str) else "",
        )
        for row in items
    ]
    order: Sequence[int] = sorted(range(len(items)), key=idents.__getitem__)
    for pos in range(len(keys) - 1, -1, -1):
        desc = keys[pos].desc
        order = sorted(order, key=lambda i, p=pos, d=desc: _sort_key(values[i][p], d), reverse=desc)
    return [items[i] for i in order]
