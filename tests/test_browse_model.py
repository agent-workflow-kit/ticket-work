"""The pure view model of ``browse`` (no Textual, no terminal): the layout at every size, the
reducer, marks, sanitizing and the help. Runs with and without the extra."""

from __future__ import annotations

import random
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from ticket_work.browse import cells, keys, model
from ticket_work.browse.model import Quit, State

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)

HOSTILE_TITLES = [
    "plain title",
    "\x1b[31mred\x1b[0m \x1b]52;c;ZXZpbA==\x07 osc",
    "bell\x07 nul\x00 del\x7f c1\x9b[2J",
    "‮evil‬ ⁦x⁩ ​ zero ﻿ bom",
    "[@click=app.quit]x[/] [bold red]y[/bold red] [link=http://x]z[/link]",
    "日本語のとても長いタイトル" * 6,
    "é" * 40 + " combining",
    "👩‍👩‍👧 family 🇨🇦 flag",
    "x" * 100_000,
    "tab\tnewline\ncr\rend",
    "",
    "\ud800 lone surrogate",
    "☰☷ ⚊⚏ ䷀䷿ 𝌀𝍖 𝍠𝍶 trigrams and hexagrams",
    "a\u0903b\u093ec \u0e33 spacing marks and sara am",
    "ᄀᅠ ᄀ\u1160\u11a8 hangul jamo",
    "👍🏽 👋🏿 skin tones \u200d joiner",
    "\u0301\u0300 leading combining marks",
]

CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
BIDI = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]")


def row(
    n: int,
    *,
    title: str = "a title",
    phase: str = "working",
    attention: list[str] | None = None,
    prs: list[dict[str, Any]] | None = None,
    updated: str = "2026-12-14T11:00:00Z",
    site: str = "jira",
) -> dict[str, Any]:
    return {
        "id": f"{site}:PROJ-{n}",
        "site": site,
        "key": f"PROJ-{n}",
        "title": title,
        "phase": phase,
        "attention": attention or [],
        "needs_attention": bool(attention),
        "prs": prs or [],
        "updated": updated,
        "created": updated,
    }


def rows(count: int) -> list[dict[str, Any]]:
    return [row(n) for n in range(1, count + 1)]


def state(items: list[dict[str, Any]], **kwargs: Any) -> State:
    return State(items, now=NOW, **kwargs)


def width_ok(lines: list[str], width: int) -> bool:
    return all(cells.cell_len(line) <= width for line in lines)


# --- layout at every size ----------------------------------------------------------------------


def layout_sizes() -> list[tuple[int, int]]:
    """Every width and height from 1 to 45 (the edges of both thresholds) and a fixed-seed sample
    of pairs up to 200x60."""
    sizes = [(w, h) for h in range(1, 46) for w in range(1, 46)]
    rng = random.Random(1234)
    sizes += [(rng.randint(1, 200), rng.randint(1, 60)) for _ in range(300)]
    return sizes


def test_view_layout_all_sizes() -> None:
    items = [row(n, title=HOSTILE_TITLES[n % len(HOSTILE_TITLES)]) for n in range(1, 26)]
    items[3] = row(
        4,
        attention=["a", "b"],
        prs=[
            {"pr": "h/p#12", "pr_state": "merged", "draft": False, "counts": True},
            {"pr": "h/p#13", "pr_state": "open", "draft": True, "counts": True},
        ],
    )
    for width, height in layout_sizes():
        s = state(items, has_result_file=True)
        s.handle("j", (width, height))
        s.handle("j", (width, height))
        s.marks.add(items[5]["id"])
        screen = s.view_state((width, height))
        lines = screen.lines
        where = (width, height)
        assert len(lines) <= height, where
        assert width_ok(lines, width), where
        for line in lines:
            assert not CONTROL.search(line) and not BIDI.search(line), (where, repr(line))
        markers = [line for line in lines if line.startswith(">")]
        if width < model.MIN_WIDTH or height < model.MIN_HEIGHT:
            assert lines == [cells.cut(model.TOO_SMALL, width)] or lines == [], where
            assert len(markers) <= 1 and screen.cursor is None, where
            continue
        assert len(lines) == height, where
        assert len(markers) == 1, (where, lines)
        assert screen.cursor == lines.index(markers[0]), where
        assert lines[0].startswith("ticket-work browse  25 items"), where
        assert s.selected_id == items[2]["id"], where


def test_the_selection_stays_visible_while_moving_and_resizing() -> None:
    s = state(rows(100))
    for size in [(80, 24), (40, 10), (200, 60), (50, 12)]:
        for key in ["pgdn", "pgdn", "end", "k", "home", "pgdn", "j"]:
            s.handle(key, size)
            screen = s.view_state(size)
            marked = [line for line in screen.lines if line.startswith(">")]
            assert len(marked) == 1 and screen.cursor is not None
            assert screen.lines[screen.cursor] == marked[0]
    s.handle("end", (80, 24))
    screen = s.view_state((80, 24))
    assert screen.cursor is not None and "PROJ-100" in screen.lines[screen.cursor]


def test_too_small_screen_is_one_message_and_only_q_acts() -> None:
    s = state(rows(5))
    assert s.view((39, 24)) == ["terminal too small (need 40x10)"]
    lines = s.view((39, 24))
    assert len(lines) == 1 and "too small" in lines[0] and "40x10" in lines[0]
    assert "too small" in s.view((40, 9))[0]
    assert s.handle("j", (39, 9)) == []
    assert s.handle("space", (39, 9)) == []
    assert s.marks == set()
    assert s.handle("?", (39, 9)) == []
    assert s.handle("q", (39, 9)) == [Quit("back", ())]
    assert s.handle("ctrl+c", (39, 9)) == [Quit("back", ())]


def test_resize_keeps_the_selection() -> None:
    s = state(rows(30))
    for _ in range(12):
        s.handle("j", (100, 24))
    chosen = s.selected_id
    for size in [(1, 1), (39, 9), (200, 60), (40, 10), (80, 24)]:
        s.view(size)
        assert s.selected_id == chosen


# --- columns -------------------------------------------------------------------------------------


def test_columns_at_a_wide_size() -> None:
    items = [
        row(
            1,
            title="fix the thing",
            phase="in_review",
            attention=["x", "y"],
            prs=[
                {"pr": "host/o/r#123", "pr_state": "open", "draft": False, "counts": True},
                {"pr": "host/o/r#9", "pr_state": "merged", "draft": False, "counts": True},
                {"pr": "host/o/r#8", "pr_state": "closed", "draft": False, "counts": False},
            ],
            updated="2026-12-14T09:00:00Z",
        ),
        row(
            2,
            phase="merged",
            prs=[{"pr": "h/p#7", "pr_state": "open", "draft": True, "counts": True}],
        ),
    ]
    lines = state(items).view((120, 24))
    body = [line for line in lines if "PROJ-" in line]
    assert len(body) == 2
    first = body[0]
    assert first.startswith(">")
    assert "jira:PROJ-1" in first and "in_review" in first
    assert "!2" in first and "#123 open +1" in first and "3h" in first
    assert first.rstrip().endswith("fix the thing")
    assert "#7 draft" in body[1] and " - " in body[1]  # no attention: a dash, not blank


def test_columns_are_dropped_with_the_width_title_then_pr() -> None:
    items = [row(1, title="THE-TITLE", prs=[{"pr": "h/p#5", "pr_state": "open", "counts": True}])]
    wide = "\n".join(state(items).view((100, 24)))
    mid = "\n".join(state(items).view((70, 24)))
    narrow = "\n".join(state(items).view((45, 24)))
    assert "THE-TITLE" in wide and "#5 open" in wide
    assert "THE-TITLE" not in mid and "#5 open" in mid
    assert "THE-TITLE" not in narrow and "#5 open" not in narrow
    assert "PROJ-1" in narrow and "working" in narrow


def test_the_id_is_cut_from_the_left_so_the_key_stays_visible() -> None:
    item = row(12345, site="a-very-long-site-name-indeed")
    line = [x for x in state([item]).view((80, 24)) if "12345" in x][0]
    assert "PROJ-12345" in line and "…" in line


def test_age_formats() -> None:
    def age(updated: str) -> str:
        s = state([row(1, updated=updated)])
        return [x for x in s.view((100, 24)) if "PROJ-1" in x][0]

    assert " 30s " in age("2026-12-14T11:59:30Z")
    assert " 5m " in age("2026-12-14T11:55:00Z")
    assert " 4h " in age("2026-12-14T08:00:00Z")
    assert " 3d " in age("2026-12-11T12:00:00Z")
    assert " ? " in age("not a time")
    assert " 0s " in age("2027-01-01T00:00:00Z")  # the future is not negative


def test_rows_of_an_unfamiliar_shape_do_not_raise() -> None:
    odd: list[Any] = [
        {},
        {"id": 5, "phase": None, "attention": "oops", "prs": 3, "title": ["x"]},
        {"id": "a:B-1", "prs": [None, 4, {"counts": True}], "updated": 12},
        "not a mapping",
        None,
    ]
    s = state(odd)
    for size in [(120, 24), (40, 10)]:
        lines = s.view(size)
        assert width_ok(lines, size[0])
    s.handle("j", (80, 24))
    s.handle("space", (80, 24))
    s.handle("o", (80, 24))


# --- states ---------------------------------------------------------------------------------------


def test_empty_store_message_and_keys() -> None:
    s = state([])
    text = "\n".join(s.view((80, 24)))
    assert "No work items. Start one with `ticket-work start`." in text
    assert s.handle("j", (80, 24)) == []
    assert s.handle("space", (80, 24)) == []
    assert s.handle("o", (80, 24)) == []
    assert s.handle("q", (80, 24)) == [Quit("back", ())]


def test_empty_result_names_the_query() -> None:
    s = state([], query_text="phase = 'x'")
    text = "\n".join(s.view((100, 24)))
    assert "No work items match the query" in text and "phase = 'x'" in text


def test_the_warning_is_shown_on_the_status_line() -> None:
    s = state(rows(2), warning="browse.query is invalid: bad\x1b[2J")
    text = "\n".join(s.view((100, 24)))
    assert "browse.query is invalid" in text and "\x1b" not in text


# --- marks and open -------------------------------------------------------------------------------


def test_marks_are_words_and_symbols_and_toggle() -> None:
    s = state(rows(3))
    size = (80, 24)
    assert s.handle("space", size) == []
    lines = s.view(size)
    first = [x for x in lines if "PROJ-1" in x][0]
    second = [x for x in lines if "PROJ-2" in x][0]
    assert first.startswith(">*") and second.startswith("  ")
    assert any("1 marked" in x for x in lines)
    s.handle("space", size)
    assert s.marks == set() and not any("marked" in x for x in s.view(size))


def test_open_returns_the_marked_ids_in_list_order() -> None:
    s = state(rows(5), has_result_file=True)
    size = (80, 24)
    s.handle("j", size)
    s.handle("j", size)
    s.handle("space", size)  # PROJ-3
    s.handle("home", size)
    s.handle("space", size)  # PROJ-1
    assert s.handle("o", size) == [Quit("open", ("jira:PROJ-1", "jira:PROJ-3"))]


def test_open_with_no_marks_takes_the_highlighted_item() -> None:
    s = state(rows(5), has_result_file=True)
    s.handle("j", (80, 24))
    assert s.handle("o", (80, 24)) == [Quit("open", ("jira:PROJ-2",))]


def test_open_without_a_result_file_is_refused_with_a_note() -> None:
    s = state(rows(3))
    assert s.handle("o", (80, 24)) == []
    assert "--result-file" in "\n".join(s.view((100, 24)))


def test_open_skips_rows_without_a_usable_id() -> None:
    s = state([{"title": "x"}, row(2)], has_result_file=True)
    assert s.handle("o", (80, 24)) == []  # the highlighted one has no id
    s.handle("j", (80, 24))
    assert s.handle("o", (80, 24)) == [Quit("open", ("jira:PROJ-2",))]


def test_quit_keys_give_back_with_no_ids_even_with_marks() -> None:
    s = state(rows(3), has_result_file=True)
    s.handle("space", (80, 24))
    for key in ("q", "ctrl+q", "ctrl+c"):
        assert s.handle(key, (80, 24)) == [Quit("back", ())]


def test_set_rows_keeps_the_selection_on_the_same_id_and_prunes_marks() -> None:
    s = state(rows(10))
    for _ in range(4):
        s.handle("j", (80, 24))
    s.handle("space", (80, 24))
    chosen = s.selected_id
    s.set_rows(list(reversed(rows(10))), NOW)
    assert s.selected_id == chosen and chosen in s.marks
    s.set_rows([r for r in rows(10) if r["id"] != chosen], NOW)
    assert s.selected_id is not None and s.selected_id != chosen
    assert s.marks == set()
    assert "no longer listed" in "\n".join(s.view((100, 24)))
    s.set_rows([], NOW)
    assert s.selected_id is None


def test_set_rows_to_an_empty_list_does_not_claim_a_move() -> None:
    s = state(rows(3))
    s.set_rows([], NOW)
    assert s.status == ""
    assert "moved to the nearest" not in "\n".join(s.view((100, 24)))


# --- pull request references ----------------------------------------------------------------------


def pr_line(ref: str, pr_state: str = "merged", extra: int = 0) -> str:
    prs = [{"pr": ref, "pr_state": pr_state, "draft": False, "counts": True}]
    prs += [{"pr": "h/p#1", "pr_state": "open", "counts": True}] * extra
    item = row(1, prs=prs, title="")
    return [x for x in state([item]).view((100, 24)) if "PROJ-1" in x][0]


@pytest.mark.parametrize(
    ("ref", "number"),
    [
        ("host/o/r#123", "#123"),
        ("#9", "#9"),
        ("https://git.example.org/o/r/pull/12", "#12"),
        ("https://git.example.org/o/r/pull/12?diff=split#files", "#12"),
        ("https://git.example.org/o/r/pull/12#5", "#12"),
        ("https://git.example.org/o/r/-/merge_requests/345#note_9", "#345"),
        ("https://git.example.org/o/repo-v2", "repo-v2"),
        ("https://git.example.org/o/r/-/merge_requests/345", "#345"),
        ("https://git.example.org/o/r/issues/77", "#77"),
        ("https://git.example.org/" + "long/" * 20 + "x", "x"),
    ],
)
def test_a_pull_request_reference_is_shown_as_a_short_number_and_the_state_fits(
    ref: str, number: str
) -> None:
    line = pr_line(ref)
    assert f"{number} merged" in line


@pytest.mark.parametrize("extra", [0, 1, 12])
def test_the_pull_request_state_always_fits_its_column(extra: int) -> None:
    for ref in ("https://" + "h" * 60 + "/o/r/pull/123456789", "r" * 80):
        for pr_state in ("open", "closed", "merged", "draft"):
            line = pr_line(ref, pr_state, extra)
            cell = line[2 + 14 + 1 + 10 + 1 + 4 + 1 :][: model.PR_WIDTH]
            assert pr_state in cell, (ref, pr_state, cell)
            if extra:
                assert f"+{extra}" in cell


# --- row ids --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        "x; rm -rf ~ $(id)\n../..",
        "a" * 300,
        "bad id",
        "jira:PROJ-1\n",
        "a/b",
        "é:K-1",
    ],
)
def test_a_row_with_an_id_outside_the_work_id_grammar_shows_but_is_never_marked_or_opened(
    bad: str,
) -> None:
    s = state([{**row(1), "id": bad}, row(2)], has_result_file=True)
    assert s.selected_id is None
    first = [x for x in s.view((100, 24)) if x.startswith(">")][0]
    assert " ?" in first and bad[:20] not in first
    s.handle("space", (100, 24))
    assert s.marks == set()
    assert "no id to mark" in "\n".join(s.view((100, 24)))
    assert s.handle("o", (100, 24)) == []
    s.handle("j", (100, 24))
    s.handle("space", (100, 24))
    assert s.handle("o", (100, 24)) == [Quit("open", ("jira:PROJ-2",))]


def test_open_lists_a_duplicated_id_once() -> None:
    s = state([row(1), row(2), row(1)], has_result_file=True)
    s.handle("space", (100, 24))
    s.handle("j", (100, 24))
    s.handle("space", (100, 24))
    assert s.handle("o", (100, 24)) == [Quit("open", ("jira:PROJ-1", "jira:PROJ-2"))]


# --- more sanitizing ------------------------------------------------------------------------------


def test_a_title_with_an_escape_sequence_shows_the_marker_in_the_lines() -> None:
    lines = state([row(1, title="\x1b[31mred\x1b]0;x\x07")]).view((120, 24))
    text = "\n".join(lines)
    assert "<U+001B>[31mred<U+001B>]0;x<U+0007>" in text and not CONTROL.search(text)


def test_the_query_text_of_an_empty_store_is_sanitized_and_literal() -> None:
    text = "\n".join(state([], query_text="\x1b[31m[red]").view((100, 24)))
    assert "<U+001B>[31m[red]" in text and "\x1b" not in text


def test_a_pull_request_state_with_controls_leaves_none() -> None:
    line = pr_line("h/p#1", "\x1b]0;x\x07")
    assert not CONTROL.search(line) and "\x1b" not in line


def test_a_pull_request_reference_with_an_escape_leaves_no_control() -> None:
    line = pr_line("\x1b[31m#1")
    assert not CONTROL.search(line) and "#1 merged" in line


def test_wrap_keeps_a_word_that_fits_exactly_on_one_line() -> None:
    assert model._wrap("abcde", 5) == ["abcde"]
    assert model._wrap("ab cde", 6) == ["ab cde"]
    assert model._wrap("abcdef", 5) == ["abcde", "f"]
    assert model._wrap("日本", 4) == ["日本"]


def test_an_id_cut_on_the_left_never_starts_with_a_combining_mark() -> None:
    # the cut falls between a base and its mark: the orphaned mark is popped
    assert cells.cut("xa\u0301bcd", 4, left=True) == "…bcd"
    assert cells.cut("ab\u0301cdef", 5, left=True) == "…cdef"


def test_the_help_ends_on_its_last_line_after_end_and_pgdn() -> None:
    size = (80, 10)
    s = state(rows(3))
    s.handle("?", size)
    s.handle("end", size)
    last = [x for x in s.view(size)[1:-1] if x][-1]
    s.handle("pgdn", size)
    shown = s.view(size)[1:-1]
    assert last in shown and any(shown)
    assert shown[-1] != "" or shown[-2] != ""


# --- movement -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("keys_pressed", "expected"),
    [
        (["j"], 1),
        (["down", "down"], 2),
        (["k"], 0),
        (["up"], 0),
        (["end"], 49),
        (["G"], 49),
        (["end", "home"], 0),
        (["end", "g"], 0),
        (["pgdn"], 19),
        (["pgdn", "pgup"], 0),
        (["end", "j"], 49),
    ],
)
def test_movement(keys_pressed: list[str], expected: int) -> None:
    s = state(rows(50))
    for key in keys_pressed:
        s.handle(key, (80, 24))
    assert s.index == expected


def test_a_key_of_a_later_stage_says_so_and_does_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """No stage is later any more; the mechanism stays for a key bound ahead of its stage."""
    monkeypatch.setattr(keys, "LAST_STAGE_IMPLEMENTED", 6)
    s = state(rows(3))
    assert s.handle("s", (80, 24)) == []
    assert "not available in this version" in "\n".join(s.view((100, 24)))
    assert s.index == 0 and s.marks == set()


def test_an_unknown_key_does_nothing() -> None:
    s = state(rows(3))
    for key in ["z", "ctrl+z", "f5", "", "\x1b", "é", "x" * 1000]:
        assert s.handle(key, (80, 24)) == []


# --- sanitizing -----------------------------------------------------------------------------------


@pytest.mark.parametrize("title", HOSTILE_TITLES)
def test_hostile_text_is_plain_sanitized_cells(title: str) -> None:
    s = state([row(1, title=title)], warning=title)
    for size in [(200, 60), (100, 24), (40, 10)]:
        lines = s.view(size)
        assert width_ok(lines, size[0])
        for line in lines:
            assert not CONTROL.search(line), repr(line)
            assert not BIDI.search(line), repr(line)
            assert "\n" not in line
    wide = "\n".join(s.view((200, 60)))
    if "[@click" in title:
        assert "[@click=app.quit]x[/]" in wide  # kept as text, not interpreted
    if "\x1b" in title:
        assert "<U+001B>" in wide


def test_a_hostile_id_and_phase_are_sanitized_too() -> None:
    item = row(1)
    item["id"] = "jira:\x1b]0;x\x07PROJ-1"
    item["phase"] = "‮phase"
    lines = state([item]).view((120, 24))
    text = "\n".join(lines)
    assert "\x1b" not in text and "‮" not in text and "<U+202E>" in text
    assert state([item], has_result_file=True).handle("o", (80, 24)) == []  # not a work id


# --- no color -------------------------------------------------------------------------------------


def test_every_state_is_distinguishable_in_plain_text() -> None:
    """The lines carry no styling at all, so nothing can depend on color: the selected, the marked,
    the attention and the pull request states each differ in the characters themselves."""
    items = [
        row(1),
        row(2, attention=["x"]),
        row(3, prs=[{"pr": "h/p#1", "pr_state": "merged", "counts": True}]),
        row(4),
    ]
    s = state(items)
    s.handle("j", (100, 24))
    s.handle("j", (100, 24))
    s.handle("space", (100, 24))
    lines = s.view((100, 24))
    by_key = {n: next(x for x in lines if f"PROJ-{n} " in x) for n in range(1, 5)}
    assert by_key[3].startswith(">*")
    assert by_key[1].startswith("  ") and by_key[4].startswith("  ")
    assert "!1" in by_key[2] and "!1" not in by_key[1]
    assert "merged" in by_key[3]
    assert all("\x1b" not in x for x in lines)


# --- help -----------------------------------------------------------------------------------------


def test_help_is_generated_from_the_binding_list() -> None:
    s = state(rows(3))
    assert s.handle("?", (120, 60)) == []
    text = "\n".join(s.view((120, 60)))
    for binding in keys.BINDINGS:
        assert binding.keys in text, binding.keys
    assert text.count("not in this version") == sum(not b.available for b in keys.BINDINGS)


def test_help_keys_and_closing() -> None:
    s = state(rows(3), has_result_file=True)
    s.handle("?", (80, 24))
    assert s.handle("j", (80, 24)) == []
    assert s.handle("space", (80, 24)) == [] and s.marks == set()  # list keys do not act
    assert s.handle("o", (80, 24)) == []
    s.handle("escape", (80, 24))
    assert "ticket-work browse" in s.view((80, 24))[0] and "Keys" not in s.view((80, 24))[0]
    s.handle("?", (80, 24))
    s.handle("?", (80, 24))
    assert not s.help_open
    s.handle("?", (80, 24))
    assert s.handle("q", (80, 24)) == [Quit("back", ())]


@pytest.mark.parametrize("size", [(40, 10), (60, 12), (80, 24), (200, 60), (45, 11)])
def test_help_scrolls_and_every_entry_is_reachable(size: tuple[int, int]) -> None:
    s = state(rows(3))
    s.handle("?", size)
    seen: set[str] = set()
    for _ in range(80):
        lines = s.view(size)
        assert len(lines) == size[1] and width_ok(lines, size[0])
        seen.update(lines)
        s.handle("pgdn", size)
    s.handle("end", size)
    blob = "\n".join(seen)
    for binding in keys.BINDINGS:
        assert cells.cut(binding.keys, size[0]) in blob


# --- import hygiene -------------------------------------------------------------------------------


def test_the_view_model_imports_without_textual_and_rich() -> None:
    code = (
        "import sys\n"
        f"sys.path.insert(0, {str(ROOT / 'src')!r})\n"
        "sys.modules['textual'] = None\n"
        "sys.modules['rich'] = None\n"
        "import ticket_work.browse.model, ticket_work.browse.cells, "
        "ticket_work.browse.keys, ticket_work.browse.source, ticket_work.browse.detail, "
        "ticket_work.browse.reads, ticket_work.browse.refresh, ticket_work.browse.actions, "
        "ticket_work.browse.children\n"
        "print('ok')\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=60,
        env={},
        check=False,
    )
    assert done.stdout.strip() == "ok", done.stderr


# --- cells ----------------------------------------------------------------------------------------


def test_cut_by_cell_width() -> None:
    assert cells.cut("abcdef", 6) == "abcdef"
    assert cells.cut("abcdef", 4) == "abc…"
    assert cells.cut("abcdef", 1) == "…"
    assert cells.cut("abcdef", 0) == ""
    assert cells.cut("日本語", 5) == "日本…"
    assert cells.cut("日本語", 4) == "日…"  # never half of a wide character
    assert cells.cut("abcdef", 4, left=True) == "…def"
    assert cells.cell_len("é") == 1 and cells.cell_len("日") == 2
    assert cells.cut("\u0301abcd", 3, left=True).startswith("…")
    assert cells.fit("ab", 4) == "ab  " and cells.cell_len(cells.fit("日本語", 5)) == 5
