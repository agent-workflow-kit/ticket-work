"""The query engine (``ticket_work.query``): grammar, bounds, hostile input, three-valued logic,
order. No store and no Textual (test_query_imports_no_textual)."""

from __future__ import annotations

import random
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from ticket_work import query
from ticket_work.query import (
    UNKNOWN,
    Budget,
    QueryError,
    RowFields,
    evaluate,
    like_match,
    matches,
    parse,
    sort_rows,
)

NOW = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)


def stamp(delta: timedelta) -> str:
    return (NOW - delta).strftime("%Y-%m-%dT%H:%M:%SZ")


def row(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": "s:AB-1",
        "site": "s",
        "key": "AB-1",
        "board": "main",
        "title": "Fix the Parser",
        "phase": "working",
        "needs_attention": False,
        "repo": "host/o/r",
        "branch": "feat/ab-1",
        "job": None,
        "agent": None,
        "pending": [],
        "merge_wait": None,
        "labels": ["ticket=AB-1", "owner=ticket-work", "repo=host/o/r", "board=main"],
        "created": stamp(timedelta(days=10, hours=3)),
        "updated": stamp(timedelta(minutes=30)),
        "attention": [],
        "prs": [],
    }
    base.update(over)
    return base


def bad(text: object, reason: str = "bad_query") -> QueryError:
    with pytest.raises(QueryError) as info:
        parse(text)
    assert info.value.reason == reason
    return info.value


def ev(text: str, r: dict[str, Any] | None = None) -> bool | None:
    return evaluate(parse(text), r if r is not None else row(), NOW)


# --- grammar -------------------------------------------------------------------------------------


def test_blank_query_matches_everything() -> None:
    assert parse("").where is None
    assert ev("") is True
    assert parse("   ").where is None and parse("   ").order_by == ()
    assert ev("   ") is True


def test_quotes_parentheses_and_operators_need_no_spaces() -> None:
    assert parse("phase='x'AND phase='y'").where == parse("phase = 'x' AND phase = 'y'").where
    assert parse("(phase='x')OR(pending>3)").where == parse("(phase = 'x') OR (pending > 3)").where
    assert parse("phase IN('x','y')").where == parse("phase IN ('x', 'y')").where
    bad("phase='x'ANDphase='y'")  # two words still need a space


def test_precedence_not_over_and_over_or() -> None:
    q = parse("needs_attention OR foreground AND NOT needs_attention")
    assert isinstance(q.where, query.Or)
    assert isinstance(q.where.items[1], query.And)
    assert q.where.items[1].items[1] == query.Not(query.BoolField("needs_attention"))


def test_keywords_and_fields_are_case_insensitive() -> None:
    assert (
        parse("PHASE = 'x' and Not NEEDS_ATTENTION").where
        == parse("phase = 'x' AND NOT needs_attention").where
    )


@pytest.mark.parametrize("op", ["=", "!=", "<>", "<", "<=", ">", ">="])
def test_comparison_operators(op: str) -> None:
    node = parse(f"pending {op} 3").where
    assert isinstance(node, query.Cmp)
    assert node.op == ("!=" if op == "<>" else op)


def test_string_escape_and_backslash() -> None:
    assert parse("title = 'it''s'").where == query.Cmp("title", "=", "it's")
    assert parse(r"title = 'a\b'").where == query.Cmp("title", "=", "a\\b")


@pytest.mark.parametrize(
    ("text", "seconds"),
    [("1w2d", 9 * 86400), ("90m", 5400), ("12h30m", 45000), ("-2d", -172800), ("0d", 0)],
)
def test_duration_literals(text: str, seconds: int) -> None:
    assert parse(f"age < {text}").where == query.Cmp("age", "<", timedelta(seconds=seconds))


@pytest.mark.parametrize("lit", ["1d1w", "1d1d", "1m1h", "1x", "d", "1.5d", "1d2", "--2d", "1D"])
def test_bad_duration_literals(lit: str) -> None:
    bad(f"age < {lit}")


@pytest.mark.parametrize("lit", ["1e3", "+1", ".5", "5.", "1.2.3", "0x10", "1_0"])
def test_bad_number_literals(lit: str) -> None:
    bad(f"pending = {lit}")


def test_number_literal_decimal() -> None:
    assert parse("pending = -3.25").where == query.Cmp("pending", "=", Decimal("-3.25"))


def test_type_mismatches() -> None:
    for text in (
        "phase = 3",
        "phase = true",
        "pending = 'x'",
        "needs_attention = 'x'",
        "needs_attention = 3",
        "labels = 3",
        "age > 3",
        "pending > 3d",
        "phase = me",
        "labels = me",
        "phase < 'x'",
        "labels < 'x'",
        "needs_attention < true",
        "text = 'x'",
        "text < 'x'",
    ):
        bad(text)


def test_me_is_never_a_word_here() -> None:
    bad("phase = me")
    bad("me")
    bad("me = 'x'")
    assert parse("phase = 'me'").where == query.Cmp("phase", "=", "me")


def test_boolean_fields_bare_and_compared() -> None:
    flag = query.BoolField("needs_attention")
    assert parse("needs_attention").where == flag
    assert parse("needs_attention = true").where == flag
    assert parse("needs_attention = false").where == query.Not(flag)
    assert parse("needs_attention != true").where == query.Not(flag)
    assert parse("needs_attention <> false").where == flag
    assert parse("NOT needs_attention").where == query.Not(flag)


def test_non_boolean_field_needs_an_operator() -> None:
    for text in ("phase", "phase AND needs_attention", "pending"):
        bad(text)


def test_in_and_not_in() -> None:
    assert parse("phase NOT IN ('a', 'b')").where == query.In("phase", ("a", "b"), negated=True)
    assert parse("labels in ('x')").where == query.In("labels", ("x",))
    for text in ("phase IN ()", "phase IN 'a'", "phase IN ('a',)", "phase IN ('a' 'b')"):
        bad(text)
    for text in ("phase IN (1)", "phase IN ('a'", "needs_attention IN (true)", "text IN ('a')"):
        bad(text)


def test_is_null_and_like() -> None:
    assert parse("job IS NULL").where == query.IsNull("job")
    assert parse("job is not null").where == query.IsNull("job", negated=True)
    for text in ("job IS", "job IS 3", "text IS NULL"):
        bad(text)
    like = parse("title NOT LIKE 'a%'").where
    assert isinstance(like, query.Like) and like.negated
    parse("text LIKE '%x%'")
    for text in ("title LIKE 3", "title LIKE phase", "pending LIKE '1%'", "age LIKE '1%'"):
        bad(text)
    bad("needs_attention LIKE 'x'")


def test_like_pattern_limits_and_escapes() -> None:
    parse("title LIKE '" + "a" * 64 + "'")
    bad("title LIKE '" + "a" * 65 + "'")
    parse("title LIKE '%a%a%a%a'")
    bad("title LIKE '%a%a%a%a%'")
    parse(r"title LIKE '\%\%\%\%\%\%'")
    bad(r"title LIKE 'abc\'")
    bad(r"title LIKE 'a\bc'")
    node = parse(r"title LIKE 'a\_b\%c\\d'").where
    assert isinstance(node, query.Like)
    assert [t for _, t in node.tokens] == list("a_b%c\\d")


# --- fields and errors ---------------------------------------------------------------------------


def test_unknown_word_in_field_position_is_unknown_field() -> None:
    err = bad("foo = 1", "unknown_field")
    assert err.position == 0
    assert bad("phase = 'x' AND staus = 'y'", "unknown_field").position == 16
    bad("base = 'main'", "unknown_field")  # the summary does not carry it
    bad("assignee = me", "unknown_field")
    bad("phase = 'x' ANDD needs_attention")  # a word that is no connective


def test_unknown_word_in_value_position_is_bad_query() -> None:
    bad("phase = foo")
    bad("phase = AND")


def test_keyword_in_field_position_is_bad_query() -> None:
    for text in ("AND needs_attention", "NOT", "IN", "ORDER = 1", "(ORDER BY age)"):
        bad(text)


def test_syntax_errors_carry_positions() -> None:
    assert bad("phase = 'x' AND").position == 15
    assert bad("(phase = 'x'").position == 12
    assert bad("phase = 'x') ").position == 11
    assert bad("title = 'abc").position == 8
    for text in ("= 3", "needs_attention AND", "needs_attention OR OR foreground", "phase == 'x'"):
        assert bad(text).position is not None
    for text in ("phase = 'x' 'y'", "()", "phase = ;", "phase = 'x';", "phase = 'x' -- c"):
        assert bad(text).position is not None


def test_order_by_reasons() -> None:
    assert query.parse("ORDER BY age DESC, phase").order_by == (
        query.OrderKey("age", True),
        query.OrderKey("phase", False),
    )
    assert bad("ORDER BY nosuch", "unknown_field").position == 9
    for word in sorted(query._KEYWORDS):  # a reserved word in the place of a field
        assert bad(f"ORDER BY {word}").position == 9
        assert bad(f"ORDER BY age, {word}").position == 14
        bad(f"ORDER BY {word.upper()}")
    for name in ("labels", "attention", "pr", "pr_state", "text"):
        assert bad(f"ORDER BY {name}", "order_by_not_allowed").position == 9
    assert bad("ORDER BY age, phase, AGE DESC").position == 21
    for text in (
        "ORDER",
        "ORDER age",
        "ORDER BY",
        "ORDER BY age,",
        "ORDER BY 3",
        "ORDER BY age DESC DESC",
    ):
        bad(text)
    bad("ORDER BY age ORDER BY phase")
    bad("needs_attention ORDER BY age WHERE needs_attention")


def test_nine_order_keys_refused_eight_fine() -> None:
    names = ["id", "key", "site", "board", "phase", "title", "repo", "branch", "job"]
    parse("ORDER BY " + ", ".join(names[:8]))
    assert bad("ORDER BY " + ", ".join(names)).position == len(
        "ORDER BY " + ", ".join(names[:8]) + ", "
    )


# --- bounds --------------------------------------------------------------------------------------


def test_nesting_depth_20_counts_each_not() -> None:
    parse("(" * 20 + "needs_attention" + ")" * 20)
    bad("(" * 21 + "needs_attention" + ")" * 21)
    parse("NOT " * 20 + "needs_attention")
    bad("NOT " * 21 + "needs_attention")
    parse("(" * 10 + "NOT " * 10 + "needs_attention" + ")" * 10)
    bad("(" * 10 + "NOT " * 11 + "needs_attention" + ")" * 10)
    parse("(" * 20 + "phase NOT IN ('a') AND title NOT LIKE 'x'" + ")" * 20)


def test_condition_cap_50() -> None:
    parse(" AND ".join(["needs_attention"] * 50))
    bad(" AND ".join(["needs_attention"] * 51))


def test_in_cap_50() -> None:
    ok = ", ".join(f"'k{i}'" for i in range(50))
    parse(f"key IN ({ok})")
    bad(f"key IN ({ok}, 'k50')")


def test_word_string_and_length_caps() -> None:
    parse("title = '" + "a" * 200 + "'")
    bad("title = '" + "a" * 201 + "'")
    bad("a" * 201 + " = 1")
    q = "needs_attention" + " " * 985
    assert len(q) == 1000
    parse(q)
    assert bad(q + " ").position == 1000


def test_digit_runs_are_capped() -> None:
    bad("pending = " + "9" * 19)
    parse("pending = " + "9" * 18)
    bad("age < " + "9" * 7 + "d")
    parse("age < " + "9" * 6 + "d")


def test_non_string_input_is_refused() -> None:
    for value in (None, b"needs_attention", 3, ["a"]):
        bad(value)


# --- hostile text --------------------------------------------------------------------------------

HOSTILE = [
    "\x00",
    "\x01",
    "\x1b",
    "\x7f",
    "\x85",
    "\t",
    "\n",
    "\r",
    "\u2028",
    "\u2029",
    "\u202e",
    "\u2066",
    "\u200b",
    "\ufeff",
    "\udc80",
    "\ud800",
]


@pytest.mark.parametrize("ch", HOSTILE)
def test_control_format_and_surrogate_characters_are_refused_everywhere(ch: str) -> None:
    for text in (
        f"needs_attention{ch}",
        f"title = 'a{ch}b'",
        f"title {ch}= 'a'",
        f"{ch}needs_attention",
    ):
        err = bad(text)
        assert err.position is not None
        assert all(" " <= c <= "~" for c in str(err))  # the message never echoes the character


def test_tab_and_newline_are_not_separators() -> None:
    bad("needs_attention\tAND foreground")
    assert bad("needs_attention\nAND foreground").position == 15


def test_non_ascii_words_refused_but_non_ascii_strings_allowed() -> None:
    for text in (
        "phas\u00e9 = 'x'",
        "\u212a = 1",  # the Kelvin sign must not fold to k
        "\uff11 = 1",  # a full-width digit
        "pending = \u0661",  # an Arabic-Indic digit
        "title = \u2019x\u2019",  # curly quotes are not string delimiters
        "titl\u0301e = 'x'",
    ):
        bad(text)
    assert parse("title = '\u00e9\u4e2d\U0001f600'").where == query.Cmp(
        "title", "=", "\u00e9\u4e2d\U0001f600"
    )


def test_error_messages_are_short_single_printable_lines() -> None:
    for text, reason in (
        ("title = 'x' AND " + "z" * 150, "unknown_field"),
        ("zz\x1b[31m = 1", "bad_query"),
        ("\u202e", "bad_query"),
        ("titl\u00e9 = 'x'", "bad_query"),
        ("ORDER BY " + "x" * 150, "unknown_field"),
    ):
        message = str(bad(text, reason))
        assert len(message) < 300 and message.isprintable() and message.isascii()
    assert "U+202E" in str(bad("\u202e"))


# --- never raises ---------------------------------------------------------------------------------

PIECES = [
    "(", ")", ",", "'", "''", " ", "AND", "OR", "NOT", "IN", "IS", "NULL", "LIKE", "me", "true",
    "false", "=", "!=", "<>", "<", "<=", ">", ">=", "phase", "labels", "text", "age", "pending",
    "needs_attention", "pr_state", "'a%'", "'x'", "3", "-2d", "1w2d", "1.5", "ORDER", "BY",
    "ASC", "DESC", "\\", "%", "_", "\u00e9", "-", ".", "\n", "\u202e", "99999999999999999999",
]  # fmt: skip


def test_parser_never_raises_fuzz() -> None:
    """Seeded random and mutated texts, hostile Unicode, a 10 MB input, deep nesting and a LIKE
    ReDoS shape: parse raises only QueryError, and evaluation either finishes or is refused as
    too_expensive (the step budget, not the clock, bounds the work)."""
    rng = random.Random(20261214)
    ok = evaluated = 0
    sample = row(
        prs=[
            {
                "pr": "h/p#1",
                "pr_state": "open",
                "draft": False,
                "link_state": "linked",
                "counts": True,
            }
        ]
    )
    seeds = [
        "phase IN ('working') AND NOT needs_attention ORDER BY age DESC",
        "title LIKE '%a%b%c%' OR (labels = 'x' AND pr_state IS NULL)",
        "age > 7d AND updated < 90m",
    ]
    texts: list[object] = []
    for _ in range(3000):
        texts.append(" ".join(rng.choice(PIECES) for _ in range(rng.randint(0, 14))))
    for _ in range(3000):
        chars = list(rng.choice(seeds))
        for _ in range(rng.randint(1, 4)):
            at = rng.randrange(len(chars) + 1)
            op = rng.choice("ird")
            if op == "i":
                chars.insert(at, rng.choice(PIECES + HOSTILE))
            elif op == "r" and chars:
                chars[min(at, len(chars) - 1)] = rng.choice(PIECES + HOSTILE)
            elif chars:
                del chars[min(at, len(chars) - 1)]
        texts.append("".join(chars))
    for _ in range(500):  # arbitrary code points, surrogates included
        texts.append(
            "".join(
                chr(rng.choice((rng.randrange(0x110000), rng.randrange(128))))
                for _ in range(rng.randint(0, 60))
            )
        )
    texts += [
        "x" * 10_000_000,
        "(" * 10_000_000,
        "'" * 1_000_000,
        "NOT " * 250_000,
        "(" * 999,
        "NOT " * 249 + "x",
        "'" * 1000,
        "title LIKE '" + "%" * 987,
        "key IN (" + "'a'," * 249,
        "1" * 1000,
        "title = '" + "''" * 495,
        "0" * 500 + "d" + "1" * 400,
        ("needs_attention OR " * 60)[:1000],
        "title LIKE '" + "%a" * 32 + "'",
        "title LIKE '%a%a%a%a" + "a" * 40 + "b'",
        "\ud800" * 100,
    ]
    for text in texts:
        try:
            parsed = parse(text)
        except QueryError as exc:
            assert exc.reason in {"bad_query", "unknown_field", "order_by_not_allowed"}
            continue
        ok += 1
        try:
            evaluate(parsed, sample, NOW)
            sort_rows([sample], parsed, NOW)
            evaluated += 1
        except QueryError as exc:
            assert exc.reason == "too_expensive"
    assert ok > 50 and evaluated > 50


def test_parser_respects_bounds() -> None:
    """No accepted query exceeds a documented bound, and a query over a bound is refused."""
    rng = random.Random(7)
    accepted = 0
    for _ in range(4000):
        text = " ".join(rng.choice(PIECES) for _ in range(rng.randint(0, 30)))
        text = text.replace("'", "'") if rng.random() < 0.5 else text
        try:
            q = parse(text)
        except QueryError:
            continue
        accepted += 1
        assert len(text) <= query.MAX_QUERY_CHARS
        assert _depth(q.where) <= query.MAX_NESTING + 1
        assert _count(q.where) <= query.MAX_CONDITIONS
        assert len(q.order_by) <= query.MAX_ORDER_KEYS
        assert len({k.field for k in q.order_by}) == len(q.order_by)
        _check_node(q.where)
    assert accepted > 100
    # and one over each bound is refused, one at each bound is accepted
    over = {
        "length": "needs_attention" + " " * 986,
        "nesting": "(" * 21 + "needs_attention" + ")" * 21,
        "conditions": " AND ".join(["needs_attention"] * 51),
        "in": "key IN (" + ",".join("'a'" for _ in range(51)) + ")",
        "like": "title LIKE '" + "a" * 65 + "'",
        "percent": "title LIKE '%a%a%a%a%'",
        "keys": "ORDER BY "
        + ", ".join(["id", "key", "site", "board", "phase", "title", "repo", "branch", "job"]),
        "word": "a" * 201,
        "string": "title = '" + "a" * 201 + "'",
    }
    for name, text in over.items():
        with pytest.raises(QueryError):
            parse(text)
        assert name


def _depth(node: query.Node | None) -> int:
    if node is None or isinstance(
        node, query.Cmp | query.In | query.IsNull | query.Like | query.BoolField
    ):
        return 0
    if isinstance(node, query.Not):
        return 1 + _depth(node.item)
    return 1 + max(_depth(i) for i in node.items)


def _count(node: query.Node | None) -> int:
    if node is None:
        return 0
    if isinstance(node, query.Not):
        return _count(node.item)
    if isinstance(node, query.And | query.Or):
        return sum(_count(i) for i in node.items)
    return 1


def _check_node(node: query.Node | None) -> None:
    if node is None:
        return
    if isinstance(node, query.In):
        assert len(node.values) <= query.MAX_IN_LIST
    if isinstance(node, query.Like):
        assert len(node.pattern) <= query.MAX_LIKE_PATTERN
        assert sum(1 for kind, _ in node.tokens if kind == "many") <= query.MAX_LIKE_PERCENT
    if isinstance(node, query.Not):
        _check_node(node.item)
    if isinstance(node, query.And | query.Or):
        for item in node.items:
            _check_node(item)


def test_max_size_query() -> None:
    """The largest query inside every limit parses and evaluates; a query inside the text limits
    can still be too expensive for a long title, and then it is refused as such."""
    big = " AND ".join(f"title NOT LIKE 'zz{n}%'" for n in range(34))  # 34 LIKE conditions
    nested = "(" * 19 + big + ")" * 19
    assert len(nested) <= query.MAX_QUERY_CHARS
    values = ", ".join(f"'v{i}'" for i in range(50))
    fits = f"phase IN ({values}) OR {nested}"
    if len(fits) > query.MAX_QUERY_CHARS:
        fits = f"phase IN ({values}) OR needs_attention"
    assert len(fits) <= query.MAX_QUERY_CHARS
    full = " AND ".join(["needs_attention = false"] * 50)
    full = full if len(full) <= query.MAX_QUERY_CHARS else " AND ".join(["foreground"] * 50)
    assert len(full) <= query.MAX_QUERY_CHARS
    assert _count(parse(full).where) == 50
    assert ev(full) is not None
    assert ev(fits) is not None
    assert ev(nested) is True
    # a LIKE shape that backtracks, 37 times, over a 512-character title
    heavy = " OR ".join(["title LIKE '%aaaaaaaab'"] * 37)
    assert len(heavy) <= query.MAX_QUERY_CHARS
    parse(heavy)
    assert ev(heavy, row(title="a" * 40)) is False  # a short title is cheap
    with pytest.raises(QueryError) as info:
        ev(heavy, row(title="a" * 1000))
    assert info.value.reason == "too_expensive" and info.value.position is None
    # each copy costs 4545 steps on a 512-character title: 22 fit in 100,000, 23 do not
    one = query.compile_like("%aaaaaaaab")
    cost = Budget()
    assert like_match("a" * 512, one, cost) is False and cost.used == 4545
    assert ev(" OR ".join(["title LIKE '%aaaaaaaab'"] * 22), row(title="a" * 512)) is False
    with pytest.raises(QueryError):
        ev(" OR ".join(["title LIKE '%aaaaaaaab'"] * 23), row(title="a" * 512))


def test_like_budget_is_exact_and_per_row() -> None:
    tokens = query.compile_like("%b")
    budget = Budget(limit=100)
    assert like_match("aab", tokens, budget) is True
    assert budget.used == 4  # '%', then 'a' and 'a' fail and backtrack, then 'b'
    assert like_match("aab", tokens, Budget(limit=4)) is True  # exactly the limit is allowed
    with pytest.raises(QueryError) as info:
        like_match("aab", tokens, Budget(limit=3))  # one over the limit is refused
    assert info.value.reason == "too_expensive"
    # a fresh Budget(limit=N) cap is checked before the spend, so used never passes the limit
    capped = Budget(limit=2)
    with pytest.raises(QueryError):
        like_match("aab", tokens, capped)
    assert capped.used == 2
    # at the evaluate level the steps of one row's conditions add up: 1 step each here
    three = parse(" AND ".join(["title LIKE 'a'"] * 3))
    four = parse(" AND ".join(["title LIKE 'a'"] * 4))
    assert evaluate(three, row(title="a"), NOW, Budget(limit=3)) is True
    with pytest.raises(QueryError) as info:
        evaluate(four, row(title="a"), NOW, Budget(limit=3))
    assert info.value.reason == "too_expensive"
    q = parse("title LIKE '%a%a%a%b'")
    for _ in range(3):  # a fresh budget per row, so the same row never accumulates
        assert evaluate(q, row(title="a" * 100), NOW) is False


def test_a_trailing_percent_costs_nothing() -> None:
    def used(text: str, pattern: str) -> int:
        budget = Budget()
        assert like_match(text, query.compile_like(pattern), budget) is True
        return budget.used

    assert used("x" * 512, "%") == 0
    assert used("x" * 512, "%%") == 0
    assert used("aaa", "a%") == 1
    assert used("aaa", "a%%") == 1
    assert used("abcdef", "ab%") == 2
    assert (
        used("x" * 512, "%x%") == 2
    )  # the leading '%' and the 'x' cost; the trailing one does not
    # a pattern that ends in '%' still fails when the part before it does not match
    assert like_match("xyz", query.compile_like("a%"), Budget()) is False
    assert like_match("xyz", query.compile_like("x_z%"), Budget()) is True
    assert like_match("", query.compile_like("%"), Budget(limit=0)) is True
    many = parse(" AND ".join(["title LIKE '%'"] * 50))
    assert evaluate(many, row(title="x" * 512), NOW, Budget(limit=0)) is True


def test_like_redos_shape_is_bounded() -> None:
    """The step count, not the clock, is what bounds a backtracking pattern: the same text and
    pattern always cost the same, and a row's budget refuses the sixth copy."""
    pattern = "%a%a%a%a" + "a" * 40 + "b"
    condition = f"title LIKE '{pattern}'"
    budget = Budget()
    assert like_match("a" * 512, query.compile_like(pattern), budget) is False
    assert budget.used == 19704
    five = parse(" OR ".join([condition] * 5))
    assert evaluate(five, row(title="a" * 1000), NOW) is False
    six = parse(" OR ".join([condition] * 6))
    with pytest.raises(QueryError) as info:
        evaluate(six, row(title="a" * 1000), NOW)
    assert info.value.reason == "too_expensive"


# --- three-valued logic --------------------------------------------------------------------------

UNK = {"title": 3, "labels": "x", "phase": None, "created": "nope", "prs": [{"pr": 1}]}


def unknown_row() -> dict[str, Any]:
    r = row()
    r.update(UNK)
    del r["job"]
    return r


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("title = 'x'", None),
        ("title != 'x'", None),
        ("NOT title = 'x'", None),
        ("title = 'x' AND foreground", None),  # job is missing: foreground is unknown too
        ("title = 'x' AND needs_attention", False),
        ("title = 'x' AND NOT needs_attention", None),
        ("title = 'x' OR NOT needs_attention", True),
        ("title = 'x' OR needs_attention", None),
        ("NOT (title = 'x' AND needs_attention)", True),
        ("title IS NULL", True),
        ("title IS NOT NULL", False),
        ("labels IS NULL", True),
        ("labels = 'a'", None),
        ("labels != 'a'", None),
        ("labels IN ('a')", None),
        ("labels NOT IN ('a')", None),
        ("labels LIKE 'a%'", None),
        ("labels NOT LIKE 'a%'", None),
        ("NOT labels LIKE 'a%'", None),
        ("age < 1d", None),
        ("age IS NULL", True),
        ("updated < 1d", True),  # updated is readable here
        ("pr = 'a'", None),
        ("pr IS NULL", True),
        ("job IS NULL", True),
        ("job = 'x'", None),
        ("foreground", None),
        ("foreground IS NULL", True),
        ("text LIKE 'a%'", None),
    ],
)
def test_truth_tables_unknown(text: str, expected: bool | None) -> None:
    assert ev(text, unknown_row()) is expected


def test_truth_tables() -> None:
    """The design's table: a known value, a known absence (null) and an unknown value."""
    known = row(job={"id": "j", "status": "running", "foreground": False})
    null = row(job=None)
    unknown = row()
    del unknown["job"]
    table = [
        # operator text, known, null, unknown
        ("job = 'running'", True, False, None),
        ("job = 'other'", False, False, None),
        ("job IN ('running', 'x')", True, False, None),
        ("job LIKE 'run%'", True, False, None),
        ("job != 'running'", False, True, None),
        ("job != 'other'", True, True, None),
        ("job NOT IN ('running')", False, True, None),
        ("job NOT LIKE 'run%'", False, True, None),
        ("job IS NULL", False, True, True),
        ("job IS NOT NULL", True, False, False),
    ]
    for text, k, n, u in table:
        assert (ev(text, known), ev(text, null), ev(text, unknown)) == (k, n, u), text


def test_kleene_connectives() -> None:
    r = row(needs_attention=True)
    del r["job"]  # "job = 'x'" is unknown, needs_attention is true
    assert ev("needs_attention AND job = 'x'", r) is None
    assert ev("needs_attention OR job = 'x'", r) is True
    assert ev("NOT needs_attention AND job = 'x'", r) is False
    assert ev("NOT needs_attention OR job = 'x'", r) is None
    assert ev("NOT (job = 'x')", r) is None


def test_a_row_is_kept_only_when_true() -> None:
    r = unknown_row()
    assert matches(parse("title = 'x'"), r, NOW) is False
    assert matches(parse("NOT title = 'x'"), r, NOW) is False
    assert matches(parse(""), r, NOW) is True


def test_set_fields() -> None:
    r = row(attention=["pr_idle", "job_failed"], labels=[], pending=["pd-aaaaaaaa"])
    assert ev("attention = 'pr_idle'", r) is True
    assert ev("attention != 'pr_idle'", r) is False
    assert ev("attention != 'other'", r) is True
    assert ev("attention IN ('x', 'job_failed')", r) is True
    assert ev("attention NOT IN ('x', 'y')", r) is True
    assert ev("attention LIKE 'pr_%'", r) is True
    assert ev("attention NOT LIKE 'pr_%'", r) is False
    assert ev("attention IS NULL", r) is False
    assert ev("labels IS NULL", r) is True
    assert ev("labels != 'x'", r) is True  # an empty set
    assert ev("labels = 'x'", r) is False
    assert ev("pending = 1", r) is True


def test_pr_state_is_unknown_while_a_counting_link_has_no_read() -> None:
    def pr(n: int, state: str | None, counts: bool) -> dict[str, Any]:
        return {
            "pr": f"h/p#{n}",
            "pr_state": state,
            "draft": None,
            "link_state": "linked",
            "counts": counts,
        }

    r = row(prs=[pr(1, "open", True), pr(2, None, False)])  # an uncounted link does not matter
    assert ev("pr_state = 'open'", r) is True
    assert ev("pr_state != 'merged'", r) is True
    assert ev("pr = 'h/p#2'", r) is True
    assert ev("prs = 2", r) is True
    r = row(prs=[pr(1, "open", True), pr(2, None, True)])
    assert ev("pr_state = 'open'", r) is None
    assert ev("pr_state != 'open'", r) is None
    assert ev("pr_state IS NULL", r) is True
    r = row(prs=[pr(1, None, False)])
    assert ev("pr_state IS NULL", r) is True and ev("pr_state = 'open'", r) is False


def test_a_field_the_row_lacks_or_holds_in_an_unknown_shape_is_unknown() -> None:
    """A newer store may add or reshape members; an unknown member is never addressable, and a
    member of a shape this version cannot read makes its conditions unknown."""
    newer = row(shiny="x", job={"id": None, "status": 7, "foreground": "yes"})
    assert ev("phase = 'working'", newer) is True  # an extra member changes nothing
    assert ev("job = 'running'", newer) is None
    assert ev("foreground", newer) is None
    for member, text in (
        ("phase", "phase = 'working'"),
        ("needs_attention", "needs_attention"),
        ("pending", "pending = 0"),
        ("attention", "attention = 'x'"),
        ("created", "age > 1d"),
        ("updated", "updated < 1d"),
        ("merge_wait", "merge_wait = 'x'"),
    ):
        r = row()
        del r[member]
        assert ev(text, r) is None, member


def test_text_comparison_is_ascii_case_insensitive_only() -> None:
    r = row(title="Stra\u00dfe \u0130stanbul \u00c9COLE")
    assert ev("title = 'STRA\u00dfE \u0130stanbul \u00c9COLE'", r) is True
    assert ev("title = 'STRASSE \u0130stanbul \u00c9COLE'", r) is False
    assert ev("title = 'Stra\u00dfe \u0130stanbul \u00e9cole'", r) is False
    assert ev("title = 'k'", row(title="K")) is True
    assert ev("title = 'K'", row(title="\u212a")) is False  # the Kelvin sign is not K


def test_compared_text_is_the_first_512_characters() -> None:
    assert ev("title LIKE '%a'", row(title="a" * 512 + "b")) is True
    assert ev("title LIKE '%b'", row(title="a" * 512 + "b")) is False
    assert ev("title = '" + "a" * 200 + "'", row(title="a" * 200)) is True


def test_durations_compare_the_age() -> None:
    r = row()
    assert ev("age > 10d", r) is True
    assert ev("age = 10d3h", r) is True
    assert ev("age < 10d3h", r) is False
    assert ev("updated < 90m", r) is True
    assert ev("updated < 10m", r) is False
    assert ev("age > -1d", r) is True


def test_text_field_looks_at_title_id_and_labels() -> None:
    r = row(title="Alpha")
    assert ev("text LIKE '%alp%'", r) is True
    assert ev("text LIKE 's:ab-%'", r) is True
    assert ev("text LIKE 'owner=ticket-%'", r) is True
    assert ev("text LIKE 'zzz'", r) is False
    assert ev("text NOT LIKE 'zzz'", r) is True
    r = row(title=5)
    assert ev("text LIKE 'zzz'", r) is None
    assert ev("text LIKE 's:ab%'", r) is True  # one match is enough


def test_foreground_and_bare_booleans() -> None:
    assert ev("foreground", row()) is False
    assert ev("foreground", row(job={"id": None, "status": "running", "foreground": True})) is True
    assert ev("NOT foreground", row()) is True
    assert ev("needs_attention = false", row()) is True
    assert ev("needs_attention IS NULL", row()) is False


# --- order ---------------------------------------------------------------------------------------


def ordered(text: str, rows: list[dict[str, Any]]) -> list[str]:
    return [r["id"] for r in sort_rows(rows, parse(text), NOW)]


def ident_row(site: str, key: str, **over: Any) -> dict[str, Any]:
    return row(id=f"{site}:{key}", site=site, key=key, **over)


def test_default_order_is_updated_descending_then_id() -> None:
    same = stamp(timedelta(hours=1))
    rows = [
        ident_row("s", "A-10", updated=same),
        ident_row("s", "A-2", updated=same),
        ident_row("s", "B-1", updated=stamp(timedelta(hours=2))),
        ident_row("s", "C-1", updated=stamp(timedelta(minutes=5))),
    ]
    assert ordered("", rows) == ["s:C-1", "s:A-2", "s:A-10", "s:B-1"]
    assert ordered("ORDER BY updated DESC", rows) == ordered("", rows)


def test_tie_order() -> None:
    """Ties end on id ascending: the site as text, the key by project then number."""
    rows = [
        ident_row("b", "A-1"),
        ident_row("a", "B-10"),
        ident_row("a", "B-2"),
        ident_row("a", "A-100"),
        ident_row("a", "A-99"),
        ident_row("a", "AB-1"),
    ]
    expected = ["a:A-99", "a:A-100", "a:AB-1", "a:B-2", "a:B-10", "b:A-1"]
    shuffled = list(rows)
    for seed in range(5):
        random.Random(seed).shuffle(shuffled)
        assert ordered("ORDER BY phase", shuffled) == expected
        assert ordered("ORDER BY phase DESC", shuffled) == expected


def test_order_by_age_and_updated_use_the_timestamps_newest_first_on_desc() -> None:
    rows = [
        ident_row("s", "A-1", created=stamp(timedelta(days=3)), updated=stamp(timedelta(days=1))),
        ident_row("s", "A-2", created=stamp(timedelta(days=1)), updated=stamp(timedelta(days=3))),
        ident_row("s", "A-3", created=stamp(timedelta(days=2)), updated=stamp(timedelta(days=2))),
    ]
    assert ordered("ORDER BY age DESC", rows) == ["s:A-2", "s:A-3", "s:A-1"]  # newest created first
    assert ordered("ORDER BY age", rows) == ["s:A-1", "s:A-3", "s:A-2"]
    assert ordered("ORDER BY updated DESC", rows) == ["s:A-1", "s:A-3", "s:A-2"]
    assert ordered("ORDER BY updated", rows) == ["s:A-2", "s:A-3", "s:A-1"]


def test_unknown_and_absent_values_sort_last_in_both_directions() -> None:
    rows = [
        ident_row("s", "A-1", merge_wait=None),
        ident_row("s", "A-2", merge_wait="others_open"),
        ident_row("s", "A-3", merge_wait=7),  # an unreadable shape
        ident_row("s", "A-4", merge_wait="agent_unfinished"),
    ]
    assert ordered("ORDER BY merge_wait", rows) == ["s:A-4", "s:A-2", "s:A-1", "s:A-3"]
    assert ordered("ORDER BY merge_wait DESC", rows) == ["s:A-2", "s:A-4", "s:A-1", "s:A-3"]
    bad_stamp = [ident_row("s", "A-1", updated="never"), ident_row("s", "A-2")]
    assert ordered("ORDER BY updated", bad_stamp) == ["s:A-2", "s:A-1"]
    assert ordered("ORDER BY updated DESC", bad_stamp) == ["s:A-2", "s:A-1"]


def test_multi_key_text_and_boolean_order() -> None:
    rows = [
        ident_row("s", "A-1", phase="working", needs_attention=True),
        ident_row("s", "A-2", phase="Working", needs_attention=False),
        ident_row("s", "A-3", phase="merged", needs_attention=False),
    ]
    assert ordered("ORDER BY phase, needs_attention DESC", rows) == ["s:A-3", "s:A-1", "s:A-2"]
    assert ordered("ORDER BY needs_attention, id DESC", rows) == ["s:A-3", "s:A-2", "s:A-1"]


def test_number_order_with_a_second_key_and_null_last() -> None:
    def pending(n: int) -> list[dict[str, Any]]:
        return [{"id": f"p{i}"} for i in range(n)]

    def pr(n: int) -> dict[str, Any]:
        return {"pr": f"h/p#{n}", "pr_state": "open", "draft": False, "link_state": "linked"}

    rows = [
        ident_row("s", "A-1", pending=pending(1), prs=[pr(1)]),
        ident_row("s", "A-2", pending=pending(3), prs=[pr(1), pr(2)]),
        ident_row("s", "A-3", pending=pending(3), prs=[pr(1)]),
        ident_row("s", "A-4", pending=pending(0), prs=[pr(1), pr(2), pr(3)]),
        ident_row("s", "A-5", pending="unreadable", prs=[]),  # unknown sorts last
    ]
    assert ordered("ORDER BY pending DESC, prs", rows) == [
        "s:A-3",
        "s:A-2",
        "s:A-1",
        "s:A-4",
        "s:A-5",
    ]
    assert ordered("ORDER BY pending, prs DESC", rows) == [
        "s:A-4",
        "s:A-1",
        "s:A-2",
        "s:A-3",
        "s:A-5",
    ]


def test_boolean_order_puts_false_first_and_unknown_last() -> None:
    rows = [
        ident_row("s", "A-1", needs_attention=True),
        ident_row("s", "A-2", needs_attention=None),
        ident_row("s", "A-3", needs_attention=False),
        ident_row("s", "A-4", needs_attention="yes"),  # an unreadable shape
    ]
    assert ordered("ORDER BY needs_attention", rows) == ["s:A-3", "s:A-1", "s:A-2", "s:A-4"]
    assert ordered("ORDER BY needs_attention DESC", rows) == ["s:A-1", "s:A-3", "s:A-2", "s:A-4"]


def test_sort_ignores_hostile_ident_members() -> None:
    rows = [row(id="x", site=3, key=None), row(id="y")]
    # an unusable site or key reads as empty, so that row sorts before one with a real key
    assert [r["id"] for r in sort_rows(rows, parse(""), NOW)] == ["x", "y"]
    assert [r["id"] for r in sort_rows(rows[::-1], parse(""), NOW)] == ["x", "y"]


# --- the module's own rules ----------------------------------------------------------------------


def test_rowfields_never_raises_on_odd_rows() -> None:
    rng = random.Random(3)
    values: list[Any] = [
        None,
        0,
        "x",
        [],
        {},
        [None],
        [1],
        {"a": 1},
        True,
        1.5,
        "2026-12-07T10:00:00Z",
    ]
    for _ in range(300):
        r = {k: rng.choice(values) for k in row()}
        fields = RowFields(r, NOW)
        for name in query.FIELDS:
            fields.get(name)
        for text in (
            "phase = 'x' OR pending > 1 OR age < 1d OR pr_state = 'open' OR foreground",
            "text LIKE 'a%'",
        ):
            evaluate(parse(text), r, NOW)
        sort_rows([r], parse("ORDER BY age, phase, pending, needs_attention, job"), NOW)
    assert RowFields(row(), NOW).get("job") is None
    assert RowFields({}, NOW).get("job") is UNKNOWN


def test_query_imports_no_textual() -> None:
    code = (
        "import sys\n"
        "sys.modules['textual'] = None\n"  # an import of textual now raises ImportError
        "import ticket_work.query, ticket_work.listquery\n"
        "loaded = [m for m, mod in sys.modules.items() if mod and m.split('.')[0] == 'textual']\n"
        "assert not loaded, loaded\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(Path(query.__file__).resolve().parent.parent)},
        check=False,
    )
    assert done.returncode == 0, done.stderr
