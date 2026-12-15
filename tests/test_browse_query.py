"""The query panel, the ``/`` filter and the retention toggle in the pure view model of ``browse``
(no Textual, no terminal, no store; run with and without the extra)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from tests.test_browse_model import HOSTILE_TITLES, row
from ticket_work import query
from ticket_work.browse import cells
from ticket_work.browse.model import Quit, ReadDetail, ReadRows, State
from ticket_work.browse.source import Snapshot

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
SIZE = (100, 30)
HEAVY = " OR ".join(["title LIKE '%aaaaaaaab'"] * 37)


def items() -> list[dict[str, Any]]:
    return [
        row(1, title="alpha parser", phase="working"),
        row(2, title="beta parser", phase="in_review", attention=["x"]),
        row(3, title="gamma", phase="merged"),
        row(4, title="delta", phase="working"),
    ]


def shown(s: State) -> list[str]:
    return [r["key"] for r in s.rows]


def make(rows: list[dict[str, Any]] | None = None, **kw: Any) -> State:
    s = State(rows if rows is not None else items(), now=NOW, **kw)
    s.universe = list(s.rows)
    return s


def press(s: State, *keys: str, size: tuple[int, int] = SIZE) -> list[Any]:
    effects: list[Any] = []
    for key in keys:
        effects += s.handle(key, size)
    return effects


def typed(s: State, text: str, size: tuple[int, int] = SIZE) -> None:
    for ch in text:
        s.handle("space" if ch == " " else ch, size)


def screen_text(s: State, size: tuple[int, int] = SIZE) -> str:
    return "\n".join(s.view(size))


# --- opening and leaving the panel ----------------------------------------------------------


def test_f_opens_the_panel_with_the_current_query_and_escape_leaves_it_alone() -> None:
    s = make(query_text="phase = 'working'", parsed=query.parse("phase = 'working'"))
    press(s, "F")
    assert s.panel is not None and s.panel.line.text == "phase = 'working'"
    typed(s, " AND needs_attention")
    press(s, "escape")
    assert s.panel is None and s.query_text == "phase = 'working'"
    assert s.parsed == query.parse("phase = 'working'")


def test_letters_typed_in_the_panel_are_text_not_commands() -> None:
    s = make()
    press(s, "F")
    typed(s, "q a r o j k F / ? G g")
    assert s.panel is not None and s.panel.line.text == "q a r o j k F / ? G g"
    assert not s.all_items and s.filter_line is None and not s.help_open


def test_ctrl_c_and_ctrl_q_still_quit_from_the_panel_and_the_filter() -> None:
    for key in ("ctrl+c", "ctrl+q"):
        for opener in ("F", "/"):
            s = make()
            press(s, opener)
            assert press(s, key) == [Quit("back", ())]


def test_digits_are_text_in_the_line_and_presets_only_with_the_preset_focus() -> None:
    s = make()
    press(s, "F")
    typed(s, "pending > 1")
    assert s.panel is not None and s.panel.line.text == "pending > 1"
    press(s, "ctrl+u")
    press(s, "tab", "1")
    assert s.panel.line.text == "needs_attention"
    press(s, "1")
    assert s.panel.line.text == ""
    press(s, "2", "3")
    assert s.panel.line.text == "phase IN ('working', 'in_review') AND pending > 0"
    press(s, "7", "x", "a")  # other keys do nothing in the preset list
    assert s.panel.line.text == "phase IN ('working', 'in_review') AND pending > 0"
    press(s, "tab")
    typed(s, "1")
    assert s.panel.line.text.endswith("pending > 01")


def test_a_preset_that_would_not_fit_says_so_and_changes_nothing() -> None:
    s = make()
    press(s, "F")
    s.panel.line.text = "title = '" + "x" * 985 + "'"  # type: ignore[union-attr]
    press(s, "tab", "2")
    assert s.panel.line.text.startswith("title = 'xxx")  # type: ignore[union-attr]
    assert "longer than the query limit" in screen_text(s)


# --- applying -------------------------------------------------------------------------------


def test_enter_applies_a_valid_query_from_the_rows_in_memory_and_reads_nothing() -> None:
    s = make()
    press(s, "F")
    typed(s, "phase = 'working'")
    effects = press(s, "enter")
    assert effects == []  # nothing to read: the rows were in memory
    assert s.panel is None
    assert shown(s) == ["PROJ-1", "PROJ-4"]  # the default order: ties on the id
    assert s.query_text == "phase = 'working'" and s.parsed is not None
    assert s.history == ["phase = 'working'"]
    assert "query applied: 2 items" in screen_text(s)


def test_a_broader_query_brings_back_rows_an_earlier_query_hid() -> None:
    s = make()
    press(s, "F")
    typed(s, "phase = 'merged'")
    press(s, "enter")
    assert shown(s) == ["PROJ-3"]
    press(s, "F", "ctrl+u")
    typed(s, "phase != 'merged'")
    press(s, "enter")
    assert shown(s) == ["PROJ-1", "PROJ-2", "PROJ-4"]
    press(s, "F", "ctrl+u", "enter")  # an empty line clears the query
    assert len(s.rows) == 4 and s.query_text is None and s.parsed is None
    assert "query cleared" in screen_text(s)


def test_order_by_of_the_applied_query_orders_the_list() -> None:
    s = make()
    press(s, "F")
    typed(s, "ORDER BY id DESC")
    press(s, "enter")
    assert shown(s) == ["PROJ-4", "PROJ-3", "PROJ-2", "PROJ-1"]


def test_an_invalid_query_is_not_applied_and_the_error_shows_its_position() -> None:
    s = make()
    before = list(s.rows)
    press(s, "F")
    typed(s, "phase = 'working' AND")
    press(s, "enter")
    assert s.panel is not None and s.rows == before and s.query_text is None and s.parsed is None
    text = screen_text(s)
    assert "error:" in text and "at position 21" in text
    lines = s.view(SIZE)
    caret = next(line for line in lines if "^" in line)
    assert caret.index("^") == 2 + 21  # under the character the error names
    assert s.history == []


def test_the_caret_follows_wide_characters() -> None:
    s = make()
    press(s, "F")
    typed(s, "title = '日本' AND ?")
    press(s, "enter")
    text = "title = '日本' AND ?"
    position = text.index("?")
    caret = next(line for line in s.view(SIZE) if "^" in line)
    assert caret.index("^") == 2 + cells.cell_len(text[:position])


def test_a_query_that_costs_too_much_keeps_the_list_and_stays_open() -> None:
    rows = items()
    rows[0]["title"] = "a" * 600
    s = make(rows)
    before = list(s.rows)
    press(s, "F")
    typed(s, HEAVY)
    press(s, "enter")
    assert s.panel is not None and s.rows == before and s.parsed is None
    assert "too" in screen_text(s).lower() and "error:" in screen_text(s)


def test_errors_for_unknown_fields_and_order_keys_name_their_position() -> None:
    s = make()
    press(s, "F")
    typed(s, "nosuch = 1")
    assert s.panel is not None and s.panel.shown.error is not None
    assert s.panel.shown.error.reason == "unknown_field"
    press(s, "ctrl+u")
    typed(s, "ORDER BY labels")
    assert s.panel.shown.error is not None
    assert s.panel.shown.error.reason == "order_by_not_allowed"


def test_the_panel_shows_the_matching_and_undecided_counts_as_you_type() -> None:
    rows = [
        row(1, prs=[{"pr": "p#1", "pr_state": "open", "counts": True}]),
        row(2, prs=[{"pr": "p#2", "pr_state": None, "counts": True}]),
        row(3),
    ]
    s = make(rows)
    press(s, "F")
    assert "no query: all 3 items" in screen_text(s)
    typed(s, "pr_state = 'open'")
    assert "1 of 3 items match; 1 undecided (not shown)" in screen_text(s)
    typed(s, " AND")  # now invalid: the counts give way to the error
    assert "nothing is applied" in screen_text(s)


def test_the_session_queries_step_with_up_and_down_and_are_in_memory_only() -> None:
    s = make()
    for text in ("phase = 'merged'", "needs_attention"):
        press(s, "F", "ctrl+u")
        typed(s, text)
        press(s, "enter")
    press(s, "F")
    assert "needs_attention" in screen_text(s) and "phase = 'merged'" in screen_text(s)
    press(s, "up")
    assert s.panel is not None and s.panel.line.text == "needs_attention"
    press(s, "up")
    assert s.panel.line.text == "phase = 'merged'"
    press(s, "down", "down")
    assert s.panel.line.text == ""


def test_applying_keeps_the_selection_on_the_same_item() -> None:
    s = make()
    press(s, "j", "j")  # PROJ-3
    press(s, "F", "ctrl+u")
    typed(s, "phase != 'working'")
    press(s, "enter")
    assert s.selected_id == "jira:PROJ-3"


def test_applying_with_the_pane_open_reads_the_detail_of_a_new_selection() -> None:
    s = make()
    press(s, "enter")  # pane on PROJ-1
    press(s, "F")
    typed(s, "phase = 'merged'")
    effects = press(s, "enter")
    assert effects == [ReadDetail("jira:PROJ-3")]
    assert s.detail_id == "jira:PROJ-3"


def test_marks_survive_a_query_that_hides_the_item_and_come_back() -> None:
    s = make()
    press(s, "space")  # marks PROJ-1
    press(s, "F")
    typed(s, "phase = 'merged'")
    press(s, "enter")
    assert s.marks == {"jira:PROJ-1"}
    press(s, "F", "ctrl+u", "enter")
    assert shown(s) == ["PROJ-1", "PROJ-2", "PROJ-3", "PROJ-4"] and "jira:PROJ-1" in s.marks


def test_nothing_in_the_panel_asks_for_a_read_or_a_quit() -> None:
    s = make()
    keys = ["F", *"phase = 'working'", "enter", "F", "tab", "1", "tab", "up", "down", "escape"]
    effects = press(s, *("space" if k == " " else k for k in keys))
    assert not [e for e in effects if isinstance(e, (ReadRows, Quit))]


# --- the empty result -----------------------------------------------------------------------


def test_a_query_that_hides_everything_says_how_many_it_and_the_age_rule_hid() -> None:
    s = make()
    s.aged_out = 3
    press(s, "F")
    typed(s, "phase = 'nothing'")
    press(s, "enter")
    assert s.rows == []
    text = screen_text(s)
    assert "4 items hidden by the query and 3 by the age rule" in text
    assert "query:" in text and "nothing" in text


# --- the / filter ---------------------------------------------------------------------------


def test_the_filter_narrows_as_you_type_and_enter_keeps_it() -> None:
    s = make()
    press(s, "/")
    assert s.filter_line is not None
    typed(s, "parser")
    assert shown(s) == ["PROJ-1", "PROJ-2"]
    assert "/parser_" in screen_text(s)
    press(s, "enter")
    assert s.filter_line is None and s.text_filter == "parser"
    assert shown(s) == ["PROJ-1", "PROJ-2"]
    assert "[filter: parser]" in screen_text(s)
    assert s.query_text is None and s.parsed is None  # it never changes the query


def test_the_filter_is_anded_with_the_query_and_the_query_text_is_untouched() -> None:
    s = make(query_text="phase = 'working'", parsed=query.parse("phase = 'working'"))
    press(s, "/")
    typed(s, "parser")
    assert shown(s) == ["PROJ-1"]
    assert s.query_text == "phase = 'working'"


def test_escape_in_the_filter_line_clears_the_filter() -> None:
    s = make()
    press(s, "/")
    typed(s, "beta")
    assert shown(s) == ["PROJ-2"]
    press(s, "escape")
    assert s.filter_line is None and s.text_filter == "" and len(s.rows) == 4


def test_escape_outside_the_line_closes_the_pane_first_then_clears_the_filter() -> None:
    s = make()
    press(s, "/")
    typed(s, "parser")
    press(s, "enter", "enter")  # keep, then open the pane
    assert s.pane_open and s.text_filter == "parser"
    press(s, "escape")
    assert not s.pane_open and s.text_filter == "parser"
    press(s, "escape")
    assert s.text_filter == "" and len(s.rows) == 4


def test_the_filter_line_edits_with_backspace_and_ctrl_u_and_keeps_letters_as_text() -> None:
    s = make()
    press(s, "/")
    typed(s, "qaF")
    assert s.text_filter == "qaF" and s.filter_line is not None and not s.all_items
    press(s, "backspace")
    assert s.text_filter == "qa"
    press(s, "ctrl+u")
    assert s.text_filter == "" and len(s.rows) == 4


def test_reopening_the_filter_starts_from_its_text() -> None:
    s = make()
    press(s, "/")
    typed(s, "pars")
    press(s, "enter", "/")
    typed(s, "er")
    assert s.text_filter == "parser"


def test_a_filter_that_matches_nothing_shows_it_in_the_empty_message() -> None:
    s = make()
    press(s, "/")
    typed(s, "zzz")
    text = screen_text(s)
    assert s.rows == [] and "filter: zzz" in text


def test_the_filter_moves_the_selection_and_reads_the_open_panes_detail() -> None:
    s = make()
    press(s, "j")  # PROJ-2
    press(s, "enter")  # pane on PROJ-2
    press(s, "/")
    effects = press(s, *"gamma")
    assert ReadDetail("jira:PROJ-3") in effects and s.detail_id == "jira:PROJ-3"


def test_the_filter_is_bounded() -> None:
    s = make()
    press(s, "/")
    s.paste("x" * 5000)
    assert len(s.text_filter) <= 200


def test_a_burst_of_filter_keystrokes_reads_nothing() -> None:
    s = make()
    press(s, "/")
    effects = press(s, *"parser", "backspace", "backspace", *"beta")
    assert not [e for e in effects if isinstance(e, ReadRows)]


# --- the retention toggle -------------------------------------------------------------------


def test_a_toggles_the_retention_rule_and_asks_for_a_read() -> None:
    s = make()
    assert press(s, "a") == [ReadRows()]
    assert s.all_items and "[all items]" in screen_text(s)
    assert "showing finished items too" in screen_text(s)
    assert press(s, "a") == [ReadRows()]
    assert not s.all_items and "[all items]" not in screen_text(s)
    assert "hiding finished items older than 24 hours" in screen_text(s)


def snapshot(universe: list[dict[str, Any]], aged: int = 0) -> Snapshot:
    return Snapshot(universe, universe=universe, aged_out=aged)


def test_a_read_answers_with_the_universe_and_the_screen_applies_its_own_query() -> None:
    s = make(query_text="phase = 'working'", parsed=query.parse("phase = 'working'"))
    more = [*items(), row(5, phase="working", title="epsilon")]
    s.apply_snapshot(snapshot(more), NOW)
    assert shown(s) == ["PROJ-1", "PROJ-4", "PROJ-5"]
    assert s.universe == more


def test_a_read_in_flight_when_the_query_changed_is_applied_with_the_new_query() -> None:
    s = make()
    press(s, "F")
    typed(s, "phase = 'merged'")
    press(s, "enter")
    s.apply_snapshot(snapshot(items()), NOW)  # an answer to a read made before the query
    assert shown(s) == ["PROJ-3"]


def test_a_read_applies_the_filter_too() -> None:
    s = make()
    press(s, "/")
    typed(s, "beta")
    press(s, "enter")
    s.apply_snapshot(snapshot(items()), NOW)
    assert shown(s) == ["PROJ-2"]


def test_a_read_on_which_the_query_costs_too_much_keeps_the_rows_and_marks_them_stale() -> None:
    s = make(query_text=HEAVY, parsed=query.parse(HEAVY))
    before = list(s.rows)
    heavy = [*items(), row(9, title="a" * 600)]
    effects = s.apply_snapshot(snapshot(heavy), NOW)
    assert effects == [] and s.rows == before and s.stale is not None
    assert s.stale[0] == "too_expensive"
    assert "[stale: too_expensive]" in screen_text(s)


def test_the_empty_counts_of_a_read_come_from_the_universe_and_the_age_rule() -> None:
    s = make(query_text="phase = 'nothing'", parsed=query.parse("phase = 'nothing'"))
    s.apply_snapshot(snapshot(items(), aged=2), NOW)
    assert s.rows == [] and s.empty == (6, 2, 4)
    s.apply_snapshot(snapshot([], aged=0), NOW)
    assert "No work items" in screen_text(s)


def test_a_universe_less_snapshot_still_works_as_before() -> None:
    s = State([], now=NOW)
    s.apply_snapshot(Snapshot(items()), NOW)
    assert len(s.rows) == 4 and s.universe is None
    press(s, "F")
    typed(s, "phase = 'merged'")
    press(s, "enter")
    assert shown(s) == ["PROJ-3"] and s.universe is not None  # the rows in memory are the base


# --- pasting --------------------------------------------------------------------------------


def test_a_paste_into_the_panel_is_plain_text_with_control_characters_dropped() -> None:
    s = make()
    press(s, "F")
    s.paste("phase\x1b[2J = 'merged'\nAND\x00 pending‮ > 0\t")
    assert s.panel is not None
    assert s.panel.line.text == "phase[2J = 'merged'AND pending > 0"


def test_a_paste_into_the_presets_focus_or_with_nothing_open_is_ignored() -> None:
    s = make()
    assert s.paste("phase = 'merged'") == [] and s.panel is None and s.filter_line is None
    press(s, "F", "tab")
    s.paste("x")
    assert s.panel is not None and s.panel.line.text == ""


def test_a_huge_paste_is_capped_at_the_engines_limit() -> None:
    s = make()
    press(s, "F")
    s.paste("a" * 10_000_000)
    assert s.panel is not None and len(s.panel.line.text) == query.MAX_QUERY_CHARS
    assert s.panel.shown.error is not None  # too long to parse as one word: shown, not raised


# --- drawing --------------------------------------------------------------------------------


def test_the_panel_draws_inside_every_size_and_never_raises() -> None:
    hostile = [t for t in HOSTILE_TITLES if "\ud800" not in t]
    rows = [row(n, title=hostile[n % len(hostile)]) for n in range(1, 12)]
    for width in list(range(1, 60)) + [79, 80, 99, 100, 120, 200]:
        for height in (1, 5, 9, 10, 11, 14, 24, 60):
            s = make(rows)
            s.history[:] = ["phase = 'a'", "x" * 900]
            s.handle("F", (width, height))
            for ch in "title = '日本語' AND (":
                s.handle("space" if ch == " " else ch, (width, height))
            s.handle("enter", (width, height))
            lines = s.view((width, height))
            assert len(lines) <= max(height, 1)
            assert all(cells.cell_len(line) <= width for line in lines)
            s.handle("escape", (width, height))
            s.handle("/", (width, height))
            s.handle("x", (width, height))
            lines = s.view((width, height))
            assert len(lines) <= max(height, 1)
            assert all(cells.cell_len(line) <= width for line in lines)


def test_the_panel_fits_its_parts_at_the_smallest_usable_size() -> None:
    s = make()
    press(s, "F", size=(40, 10))
    text = "\n".join(s.view((40, 10)))
    assert "Query" in text and ">" in text and "needs attention" in text
    assert "phase IN ('merged'" in text
    assert len(s.view((40, 10))) == 10


def test_nothing_a_user_types_reaches_the_screen_as_a_control_character() -> None:
    s = make()
    press(s, "F")
    s.paste("\x1b]52;c;ZXZpbA==\x07 \x9b2J [@click=app.quit]x[/]")
    for line in s.view(SIZE):
        assert all(ord(ch) >= 0x20 and not 0x7F <= ord(ch) <= 0x9F for ch in line), line


def test_the_pane_view_of_the_list_shows_the_active_query_and_filter_in_the_header() -> None:
    s = make(query_text="phase = 'working'", parsed=query.parse("phase = 'working'"))
    press(s, "/")
    typed(s, "parser")
    press(s, "enter")
    header = s.view(SIZE)[0]
    assert "[query]" in header and "[filter: parser]" in header and "1 item" in header


def test_a_quit_in_the_too_small_screen_still_works_with_the_panel_open() -> None:
    s = make()
    press(s, "F")
    assert press(s, "q", size=(10, 5)) == [Quit("back", ())]


# --- review round 1 -----------------------------------------------------------------------


def test_an_open_panels_counts_follow_a_new_read() -> None:
    s = make()
    press(s, "F")
    typed(s, "phase = 'working'")
    assert s.panel is not None and (s.panel.shown.matching, s.panel.shown.total) == (2, 4)
    more = [*items(), row(5, phase="working"), row(6, phase="working")]
    s.apply_snapshot(snapshot(more), NOW)
    assert (s.panel.shown.matching, s.panel.shown.total) == (4, 6)
    assert "4 of 6 items match" in screen_text(s)


def test_the_header_counts_listed_marks_and_names_the_hidden_ones() -> None:
    s = make()
    press(s, "space", "j", "space")  # PROJ-1 and PROJ-2
    assert "2 marked" in screen_text(s) and "hidden" not in screen_text(s)
    press(s, "F")
    typed(s, "phase = 'working'")
    press(s, "enter")  # PROJ-2 is in_review: hidden but still marked
    assert "1 marked (+1 hidden)" in s.view(SIZE)[0]
    press(s, "F", "ctrl+u")
    typed(s, "phase = 'merged'")
    press(s, "enter")
    assert "0 marked (+2 hidden)" in s.view(SIZE)[0]


def test_o_with_marks_only_on_hidden_items_opens_nothing_and_says_so() -> None:
    s = make(has_result_file=True)
    press(s, "space")
    press(s, "F")
    typed(s, "phase = 'merged'")
    press(s, "enter")
    assert s.marks and shown(s) == ["PROJ-3"]
    assert press(s, "o") == []
    assert "no marked item is listed" in screen_text(s)
    s.marks.clear()
    assert press(s, "o") == [Quit("open", ("jira:PROJ-3",))]  # no marks at all: the highlighted one


def test_the_caret_stays_under_the_error_when_the_line_shows_markers() -> None:
    s = make()
    press(s, "F")
    text = "title = '\u3164' AND ?"  # drawn as <U+3164>, which is wider than the character
    typed(s, text)
    press(s, "enter")
    lines = s.view(SIZE)
    drawn = next(line for line in lines if line.startswith("> "))
    caret = next(line for line in lines if "^" in line)
    assert "<U+3164>" in drawn
    assert caret.index("^") == drawn.index("?")
