"""The pure parts of the browse query panel: the line, the presets, the previews, the ``/`` filter
and the session queries (no Textual, no terminal, no store; run with and without the extra)."""

from __future__ import annotations

import random
from datetime import UTC, datetime
from typing import Any

import pytest

from ticket_work import query
from ticket_work.browse import panel

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)


# 37 backtracking LIKE conditions: too much work for a row with a long title (tests/test_query.py)
HEAVY = " OR ".join(["title LIKE '%aaaaaaaab'"] * 37)


def item(n: int, **kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": f"jira:PROJ-{n}",
        "site": "jira",
        "key": f"PROJ-{n}",
        "title": f"title {n}",
        "phase": "working",
        "attention": [],
        "needs_attention": False,
        "labels": [f"ticket=PROJ-{n}", "owner=ticket-work"],
        "pending": [],
        "prs": [],
        "updated": "2026-12-14T11:00:00Z",
        "created": "2026-12-14T10:00:00Z",
    }
    base.update(kw)
    return base


# --- the line ----------------------------------------------------------------------------------


def test_line_drops_control_format_and_separator_characters() -> None:
    line = panel.Line(100)
    assert line.insert("a\x1b[31mb\nc\td\x00‮​ e\ud800") is True
    assert line.text == "a[31mbcde"  # only the printable letters of an escape sequence stay


def test_line_never_exceeds_its_cap_and_reports_a_full_line() -> None:
    line = panel.Line(5)
    assert line.insert("abcdefgh") is True and line.text == "abcde"
    assert line.insert("x") is False and line.text == "abcde"
    line.backspace()
    assert line.insert("xyz") is True and line.text == "abcdx"


def test_a_huge_paste_is_cut_before_it_is_looked_at() -> None:
    line = panel.Line(panel.LINE_CAP)
    line.insert("a" * 10_000_000)
    assert len(line.text) == panel.LINE_CAP == 1000


def test_the_line_cap_is_the_engines_query_limit() -> None:
    assert panel.LINE_CAP == query.MAX_QUERY_CHARS
    line = panel.Line(panel.LINE_CAP, "x")
    line.insert("y" * 2000)
    query.check_text(line.text)  # what the line accepts, the engine's length check accepts


def test_line_backspace_and_clear_on_empty_text_do_nothing_wrong() -> None:
    line = panel.Line(10)
    line.backspace()
    line.clear()
    assert line.text == ""


@pytest.mark.parametrize("text", ["\U0001f469‍\U0001f469", "é" * 5, "日本語", "́"])
def test_line_text_always_passes_the_engines_character_check(text: str) -> None:
    line = panel.Line(100)
    line.insert(text)
    query.check_text(line.text)


def test_clean_input_agrees_with_the_engines_refusals_on_every_bmp_character() -> None:
    for code in range(0x20000):
        ch = chr(code)
        kept = panel.clean_input(ch, 1) == ch
        try:
            query.check_text(ch)
            accepted = True
        except query.QueryError:
            accepted = False
        assert kept == accepted, hex(code)


# --- presets -----------------------------------------------------------------------------------

TERMS = {name: term for name, _label, term in panel.PRESETS}


def test_four_presets_with_the_designed_terms() -> None:
    assert [p[0] for p in panel.PRESETS] == ["1", "2", "3", "4"]
    assert [p[2] for p in panel.PRESETS] == [
        "needs_attention",
        "phase IN ('working', 'in_review')",
        "pending > 0",
        "phase IN ('merged', 'failed', 'stopped')",
    ]
    for _key, _name, term in panel.PRESETS:
        query.parse(term)  # every preset is a query of its own


def test_a_preset_is_added_with_and_removed_again() -> None:
    for _key, _name, term in panel.PRESETS:
        assert panel.toggle_term("", term) == term
        added = panel.toggle_term("title LIKE '%x%'", term)
        assert added == f"title LIKE '%x%' AND {term}"
        assert panel.has_term(added or "", term)
        assert panel.toggle_term(added or "", term) == "title LIKE '%x%'"


def test_removing_the_first_middle_and_last_term() -> None:
    text = "needs_attention AND pending > 0 AND phase IN ('merged', 'failed', 'stopped')"
    assert panel.toggle_term(text, "needs_attention") == (
        "pending > 0 AND phase IN ('merged', 'failed', 'stopped')"
    )
    assert panel.toggle_term(text, "pending > 0") == (
        "needs_attention AND phase IN ('merged', 'failed', 'stopped')"
    )
    assert panel.toggle_term(text, "phase IN ('merged', 'failed', 'stopped')") == (
        "needs_attention AND pending > 0"
    )


def test_matching_ignores_case_and_spacing() -> None:
    assert panel.has_term("NEEDS_ATTENTION", "needs_attention")
    assert panel.has_term("title = 'a' and  PENDING>0", "pending > 0")
    assert panel.toggle_term("title = 'a' and  PENDING>0", "pending > 0") == "title = 'a'"


def test_a_term_inside_parentheses_or_an_or_is_not_a_top_level_term() -> None:
    assert not panel.has_term("(needs_attention)", "needs_attention")
    assert not panel.has_term("needs_attention OR pending > 0", "needs_attention")
    # adding to an OR wraps it so the preset still narrows the whole expression
    assert panel.toggle_term("needs_attention OR pending > 0", "prs > 0") == (
        "(needs_attention OR pending > 0) AND prs > 0"
    )
    # a text inside a string is not a term
    assert not panel.has_term("title = 'needs_attention'", "needs_attention")


def test_order_by_is_kept_after_the_added_term_and_when_one_is_removed() -> None:
    added = panel.toggle_term("title = 'a' ORDER BY age DESC", "needs_attention")
    assert added == "title = 'a' AND needs_attention ORDER BY age DESC"
    assert panel.toggle_term(added or "", "needs_attention") == "title = 'a' ORDER BY age DESC"
    assert panel.toggle_term("ORDER BY age", "needs_attention") == "needs_attention ORDER BY age"
    only = panel.toggle_term("needs_attention ORDER BY age", "needs_attention")
    assert only == "ORDER BY age"
    assert query.parse(only or "").order_by[0].field == "age"


def test_a_text_that_cannot_be_tokenized_only_gets_the_term_appended() -> None:
    assert panel.toggle_term("title = 'unterminated", "pending > 0") == (
        "title = 'unterminated AND pending > 0"
    )
    assert panel.toggle_term("a $ b", "pending > 0") == "a $ b AND pending > 0"


def test_a_preset_that_would_overflow_the_line_is_refused() -> None:
    long = "title = '" + "x" * 190 + "' AND "
    text = (long * 5)[: -len(" AND ")]
    assert panel.toggle_term(text, "needs_attention") is None
    assert panel.toggle_term("a $ " + "b" * 990, "pending > 0") is None


def test_toggling_a_preset_twice_is_the_identity_on_valid_queries() -> None:
    base = [
        "",
        "title LIKE '%a%'",
        "phase = 'working' OR phase = 'merged'",
        "NOT needs_attention",
        "labels = 'owner=x' AND pr_state = 'open' ORDER BY updated DESC, id",
        "(phase = 'a' AND pending > 1) AND prs > 2",
    ]
    for text in base:
        for _key, _name, term in panel.PRESETS:
            once = panel.toggle_term(text, term)
            assert once is not None
            query.parse(once)  # the result is still a query
            assert panel.has_term(once, term)
            twice = panel.toggle_term(once, term)
            assert twice is not None
            assert not panel.has_term(twice, term)
            query.parse(twice or "")


def test_presets_toggled_on_hostile_text_never_raise() -> None:
    rng = random.Random(99)
    alphabet = "abc()'\" ,ANDORorderbyORDER BY=<>!%_\\\x00‮日"
    for _ in range(2000):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 60)))
        for _key, _name, term in panel.PRESETS:
            result = panel.toggle_term(text, term)
            assert result is None or len(result) <= panel.LINE_CAP
            panel.has_term(text, term)


# --- previews and counts ----------------------------------------------------------------------


def test_preview_counts_matching_and_undecided_rows() -> None:
    rows = [item(1, phase="working"), item(2, phase="merged"), item(3, phase="working")]
    shown = panel.preview("phase = 'working'", rows, NOW)
    assert (shown.error, shown.matching, shown.undecided, shown.total) == (None, 2, 0, 3)
    # a pull request state that was never read is unknown, not false
    pr_rows = [
        item(1, prs=[{"pr": "p#1", "pr_state": "open", "counts": True}]),
        item(2, prs=[{"pr": "p#2", "pr_state": None, "counts": True}]),  # not read yet: unknown
        item(3, prs=[]),
    ]
    got = panel.preview("pr_state = 'open'", pr_rows, NOW)
    assert (got.matching, got.undecided, got.total) == (1, 1, 3)


def test_preview_of_a_blank_line_matches_everything() -> None:
    rows = [item(1), item(2)]
    for text in ("", "   "):
        got = panel.preview(text, rows, NOW)
        assert (got.matching, got.undecided, got.total, got.error) == (2, 0, 2, None)
        assert got.parsed is None


def test_preview_error_carries_the_position_and_reason() -> None:
    got = panel.preview("phase = 'a' AND", [item(1)], NOW)
    assert got.error is not None and got.error.reason == "bad_query"
    assert got.error.position == 15 and got.parsed is None
    unknown = panel.preview("nosuch = 1", [item(1)], NOW)
    assert unknown.error is not None and unknown.error.reason == "unknown_field"
    assert unknown.error.position == 0
    order = panel.preview("ORDER BY labels", [item(1)], NOW)
    assert order.error is not None and order.error.reason == "order_by_not_allowed"


def test_preview_too_expensive_is_an_error_not_an_exception() -> None:
    row = item(1, title="a" * 600)
    got = panel.preview(HEAVY, [item(2), row, item(3)], NOW)
    assert got.error is not None and got.error.reason == "too_expensive"
    assert got.matching == 0


def test_preview_never_raises_on_hostile_text_and_rows() -> None:
    rng = random.Random(5)
    alphabet = "ab '()=<>!,%_\\\x00\x1b日‮0123 ANDORNOTLIKEIN"
    rows: list[Any] = [item(1), {}, "not a row", None, item(2, labels="x", prs="y")]
    for _ in range(1500):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 80)))
        got = panel.preview(text, rows, NOW)
        assert got.error is None or isinstance(got.error, query.QueryError)


# --- the / filter ----------------------------------------------------------------------------


def test_filter_matches_id_title_and_labels_literally_and_case_insensitively() -> None:
    row = item(7, title="Fix the Parser", labels=["repo=Widgets", "board=main"])
    for needle in ("proj-7", "PARSER", "fix the", "repo=widgets", "jira:"):
        assert panel.filter_matches(row, needle), needle
    for needle in ("nothing", "phase", "working", "%", "title"):
        assert not panel.filter_matches(row, needle), needle  # fields are not searched


def test_filter_is_literal_no_wildcards_and_no_markup() -> None:
    row = item(1, title="50% done [bold]")
    assert panel.filter_matches(row, "50% d")
    assert panel.filter_matches(row, "[bold]")
    assert not panel.filter_matches(row, "5_% d")
    assert not panel.filter_matches(row, ".*")


def test_filter_ascii_folding_only() -> None:
    row = item(1, title="STRASSE É")
    assert panel.filter_matches(row, "strasse")
    assert not panel.filter_matches(row, "é")  # no Unicode folding, as in the engine
    assert panel.filter_matches(row, "É")


def test_an_empty_filter_keeps_everything_and_odd_rows_never_raise() -> None:
    assert panel.filter_matches(item(1), "")
    for odd in (
        None,
        "x",
        5,
        {},
        {"id": 3, "title": None, "labels": "nope"},
        {"labels": [1, None]},
    ):
        assert panel.filter_matches(odd, "x") is False


def test_filter_only_looks_at_the_first_512_characters_of_a_text() -> None:
    row = item(1, title="a" * 512 + "needle")
    assert not panel.filter_matches(row, "needle")


def test_select_rows_ands_the_filter_over_the_query_and_keeps_the_querys_order() -> None:
    rows = [
        item(1, title="alpha", updated="2026-12-14T09:00:00Z"),
        item(2, title="alpha beta", updated="2026-12-14T10:00:00Z"),
        item(3, title="gamma", updated="2026-12-14T11:00:00Z"),
    ]
    parsed = query.parse("title LIKE '%a%' ORDER BY updated DESC")
    shown = panel.select_rows(rows, parsed, "alpha", NOW)
    assert [r["key"] for r in shown] == ["PROJ-2", "PROJ-1"]
    assert [r["key"] for r in panel.select_rows(rows, parsed, "", NOW)] == [
        "PROJ-3",
        "PROJ-2",
        "PROJ-1",
    ]
    assert panel.select_rows(rows, None, "", NOW) == rows  # no query: the rows as read


def test_select_rows_propagates_too_expensive() -> None:
    with pytest.raises(query.QueryError) as caught:
        panel.select_rows([item(1, title="a" * 600)], query.parse(HEAVY), "", NOW)
    assert caught.value.reason == "too_expensive"


# --- the panel state --------------------------------------------------------------------------


def test_history_walks_older_and_newer_and_back_to_an_empty_line() -> None:
    state = panel.Panel(panel.Line(100), ["first", "second", "third"])
    assert state.step_history(older=True) and state.line.text == "third"
    assert state.step_history(older=True) and state.line.text == "second"
    assert state.step_history(older=True) and state.line.text == "first"
    assert state.step_history(older=True) and state.line.text == "first"  # stays at the oldest
    assert state.step_history(older=False) and state.line.text == "second"
    assert state.step_history(older=False) and state.line.text == "third"
    assert state.step_history(older=False) and state.line.text == "" and state.recall is None
    assert not state.step_history(older=False)


def test_history_of_nothing_changes_nothing() -> None:
    state = panel.Panel(panel.Line(100, "keep"), [])
    assert not state.step_history(older=True) and state.line.text == "keep"


def test_remember_moves_repeats_to_the_end_and_is_bounded() -> None:
    history: list[str] = []
    for text in ("a", "b", "a", "", "  "):
        panel.remember(history, text)
    assert history == ["b", "a"]
    for n in range(200):
        panel.remember(history, f"q{n}")
    assert len(history) == panel.HISTORY_CAP and history[-1] == "q199"


def test_a_whitespace_filter_is_a_literal_space_not_a_blank() -> None:
    spaced, tight = item(1, title="two words"), item(2, title="oneword", labels=[])
    spaced["labels"] = []
    assert panel.filter_matches(spaced, " ")
    assert not panel.filter_matches(tight, " ")
    kept = panel.select_rows([spaced, tight], None, " ", NOW)
    assert kept == [spaced]


def test_the_512_character_boundary_of_the_filter_holds_for_id_title_and_labels() -> None:
    tail = "a" * 512
    for field, value in (("id", tail + "b"), ("title", tail + "b"), ("labels", [tail + "b"])):
        row = item(1, labels=[])
        row[field] = value
        assert not panel.filter_matches(row, "ab"), field  # the 513th character is not compared
        assert panel.filter_matches(row, "aa"), field
    row = item(1, labels=[])
    row["title"] = "a" * 511 + "b"
    assert panel.filter_matches(row, "ab")  # the 512th character is


def test_removing_a_duplicated_preset_term_removes_every_copy() -> None:
    twice = "needs_attention AND needs_attention"
    assert panel.toggle_term(twice, "needs_attention") == ""
    assert panel.toggle_term(f"{twice} AND pending > 0", "needs_attention") == "pending > 0"
    out = panel.toggle_term("needs_attention AND x = 1 AND needs_attention", "needs_attention")
    assert out == "x = 1"
    assert not panel.has_term(out or "", "needs_attention")


def test_a_cumulative_budget_stops_a_query_over_many_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [item(n, title="a" * 40) for n in range(1, 30)]
    parsed = query.parse("title LIKE '%aaaaaaaab'")
    for row in rows:  # each row alone is far under the engine's per-row budget
        assert query.matches(parsed, row, NOW) is False
    monkeypatch.setattr(panel, "TOTAL_BUDGET", 500)
    with pytest.raises(query.QueryError) as caught:
        panel.select_rows(rows, parsed, "", NOW)
    assert caught.value.reason == "too_expensive"
    got = panel.preview("title LIKE '%aaaaaaaab'", rows, NOW)
    assert got.error is not None and got.error.reason == "too_expensive"


def test_the_cumulative_budget_leaves_an_ordinary_query_alone() -> None:
    rows = [item(n, title="a" * 40) for n in range(1, 300)]
    assert panel.preview("title LIKE '%b%' OR phase = 'working'", rows, NOW).matching == 299
    assert len(panel.select_rows(rows, query.parse("title LIKE '%b%'"), "", NOW)) == 0
