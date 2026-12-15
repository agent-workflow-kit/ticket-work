"""The detail pane, refresh, stale and empty states and ``--focus`` in the pure view model (stage 4
of the browse TUI). No Textual, no store, no clock: everything comes in as arguments."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from tests.test_browse_detail import item
from tests.test_browse_model import (
    BIDI,
    CONTROL,
    HOSTILE_TITLES,
    NOW,
    row,
    rows,
    state,
    width_ok,
)
from ticket_work.browse import cells
from ticket_work.browse.model import MIN_HEIGHT, MIN_WIDTH, ReadDetail, ReadRows, State
from ticket_work.browse.source import Focus, Snapshot

SIZE = (120, 30)
NARROW = (80, 24)
LATER = NOW + timedelta(seconds=5)


def full(n: int = 1, **fields: Any) -> dict[str, Any]:
    return item(id=f"jira:PROJ-{n}", key=f"PROJ-{n}", **fields)


def opened(count: int = 5, size: tuple[int, int] = SIZE) -> State:
    s = state(rows(count))
    assert s.handle("enter", size) == [ReadDetail("jira:PROJ-1")]
    return s


# --- opening, closing, answers ------------------------------------------------------------------


def test_enter_opens_the_pane_and_asks_for_one_read_then_closes() -> None:
    s = state(rows(3))
    assert s.handle("enter", SIZE) == [ReadDetail("jira:PROJ-1")]
    assert s.pane_open and s.detail_state == "loading"
    assert s.handle("enter", SIZE) == []
    assert not s.pane_open


def test_escape_closes_the_pane_and_otherwise_does_nothing() -> None:
    s = opened()
    assert s.handle("escape", SIZE) == []
    assert not s.pane_open
    assert s.handle("escape", SIZE) == []


def test_enter_with_nothing_selected_says_so() -> None:
    s = state([])
    assert s.handle("enter", SIZE) == []
    assert not s.pane_open and "nothing to open" in s.status
    bad = state([{"id": "bad id!", "title": "x"}])
    assert bad.handle("enter", SIZE) == [] and not bad.pane_open


def test_the_answer_fills_the_pane_and_an_answer_for_another_item_is_dropped() -> None:
    s = opened()
    s.apply_detail("jira:PROJ-2", full(2), None)  # the user was on 1, an old answer for 2
    assert s.detail is None and s.detail_state == "loading"
    s.apply_detail("jira:PROJ-1", full(1), None)
    assert s.detail_state == "ready" and s.detail is not None
    s.handle("escape", SIZE)
    s.apply_detail("jira:PROJ-1", full(1, title="late"), None)  # pane closed: dropped
    assert s.detail is None and s.detail_state == "idle"


def test_a_failed_detail_read_keeps_the_pane_and_the_old_detail() -> None:
    s = opened()
    s.apply_detail("jira:PROJ-1", full(1), None)
    s.apply_detail("jira:PROJ-1", None, "state_io")
    assert s.detail_state == "failed" and s.detail is not None
    text = "\n".join(s.view(SIZE))
    assert "detail read failed: state_io" in text
    s.apply_detail("jira:PROJ-1", full(1), None)  # recovery
    assert s.detail_state == "ready"
    assert "detail read failed" not in "\n".join(s.view(SIZE))


def test_a_vanished_item_is_told() -> None:
    s = opened()
    s.apply_detail("jira:PROJ-1", None, None, gone=True)
    assert s.detail_state == "gone"
    assert "no longer in the store" in "\n".join(s.view(SIZE))


def test_the_pane_paints_from_the_row_before_the_answer() -> None:
    s = state([row(1, title="from the row")])
    s.handle("enter", SIZE)
    text = "\n".join(s.view(SIZE))
    assert "from the row" in text and "reading detail" in text


# --- keys in the pane ---------------------------------------------------------------------------


def test_digits_toggle_sections_only_while_the_pane_is_open() -> None:
    s = state(rows(3))
    assert s.handle("2", SIZE) == [] and s.sections_open == {0, 1, 2, 3, 4}
    s.handle("enter", SIZE)
    s.apply_detail("jira:PROJ-1", full(1), None)
    s.handle("2", SIZE)
    assert 1 not in s.sections_open
    assert "[+] 2 Pull requests" in "\n".join(s.view(SIZE))
    s.handle("2", SIZE)
    assert 1 in s.sections_open
    for key in ("0", "6", "9"):
        assert s.handle(key, SIZE) == [] and s.sections_open == {0, 1, 2, 3, 4}


def test_movement_keys_scroll_the_pane_not_the_list() -> None:
    s = opened(5)
    events = [
        {"event": "e", "event_key": f"k{n}", "outcome": "applied", "reason": None, "ts": "t"}
        for n in range(20)
    ]
    s.apply_detail("jira:PROJ-1", full(1, events=events), None)
    s.handle("down", SIZE)
    s.handle("j", SIZE)
    assert s.index == 0 and s.detail_top == 2
    s.handle("k", SIZE)
    assert s.detail_top == 1
    s.handle("end", SIZE)
    s.view(SIZE)
    assert s.detail_top > 5 and s.index == 0
    s.handle("home", SIZE)
    assert s.detail_top == 0
    s.handle("pgdn", SIZE)
    assert s.detail_top > 5
    s.handle("pgup", SIZE)
    s.handle("g", SIZE)
    s.handle("G", SIZE)
    s.handle("up", SIZE)
    assert s.index == 0


def test_mark_and_open_still_work_with_the_pane_open() -> None:
    s = opened(3)
    s.handle("space", SIZE)
    assert s.marks == {"jira:PROJ-1"}


def test_the_help_has_the_key_while_the_pane_is_open() -> None:
    s = opened()
    s.handle("?", SIZE)
    assert s.help_open
    s.handle("1", SIZE)  # digits do nothing in the help
    assert s.sections_open == {0, 1, 2, 3, 4}


# --- refresh ------------------------------------------------------------------------------------


def test_r_asks_for_a_list_read_and_one_detail_read_when_the_pane_is_open() -> None:
    s = state(rows(3))
    assert s.handle("r", SIZE) == [ReadRows()]
    s.handle("enter", SIZE)
    assert s.handle("r", SIZE) == [ReadRows(), ReadDetail("jira:PROJ-1")]


def test_selection_scroll_and_pane_survive_a_refresh() -> None:
    s = state(rows(60))
    for _ in range(40):
        s.handle("j", NARROW)
    s.view(NARROW)
    s.handle("enter", NARROW)
    s.handle("2", NARROW)
    s.handle("escape", NARROW)
    for _ in range(3):
        s.handle("k", NARROW)
    s.handle("enter", NARROW)
    selected, top, sections = s.selected_id, s.top, set(s.sections_open)
    s.detail_top = 3
    refreshed = rows(60)  # the same rows
    effects = s.apply_snapshot(Snapshot(refreshed), LATER)
    assert effects == []  # nothing changed: no detail read
    assert (s.selected_id, s.top, s.sections_open, s.pane_open) == (selected, top, sections, True)
    assert s.detail_top == 3
    again = rows(60)
    again.insert(0, row(99))  # a new row above: the selection follows the id
    s.apply_snapshot(Snapshot(again), LATER)
    assert s.selected_id == selected and s.pane_open and "jira:PROJ-99" not in s.marks


def test_a_changed_selected_item_rereads_its_detail_once() -> None:
    s = opened(3)
    s.apply_detail("jira:PROJ-1", full(1), None)
    changed = rows(3)
    changed[0] = row(1, title="new title")
    assert s.apply_snapshot(Snapshot(changed), LATER) == [ReadDetail("jira:PROJ-1")]
    assert s.apply_snapshot(Snapshot(changed), LATER) == []


def test_when_the_selected_item_goes_the_pane_follows_the_new_selection() -> None:
    s = opened(3)
    s.apply_detail("jira:PROJ-1", full(1), None)
    effects = s.apply_snapshot(Snapshot(rows(3)[1:]), LATER)
    assert s.selected_id == "jira:PROJ-2"
    assert effects == [ReadDetail("jira:PROJ-2")]
    assert s.detail is None and s.detail_state == "loading"
    assert "no longer listed" in s.status


def test_an_empty_refresh_clears_the_pane_content_and_keeps_it_open() -> None:
    s = opened(1)
    s.apply_detail("jira:PROJ-1", full(1), None)
    assert s.apply_snapshot(Snapshot([], total=0), LATER) == []
    assert s.pane_open and s.detail is None
    assert "\n".join(s.view(SIZE))  # draws


# --- stale and recovery -------------------------------------------------------------------------


def test_a_failed_read_marks_the_rows_stale_and_keeps_them() -> None:
    s = state(rows(3))
    s.apply_snapshot(Snapshot(rows(3)), NOW)
    s.read_failed("state_io", LATER)
    assert len(s.rows) == 3 and s.stale == ("state_io", LATER)
    screen = s.view(SIZE)
    assert "[stale: state_io]" in screen[0]
    assert "read failed 12:00:05Z" in screen[0] and "data from 12:00:00Z" in screen[0]
    assert "r retries" in "\n".join(screen)
    narrow = s.view((MIN_WIDTH, MIN_HEIGHT))
    assert "[stale: state_io]" in narrow[0]  # the marker is first, so a cut keeps it


def test_the_next_success_clears_the_stale_mark() -> None:
    s = state(rows(3))
    s.read_failed("unsafe_state_dir", NOW)
    s.apply_snapshot(Snapshot(rows(3)), LATER)
    assert s.stale is None and "stale" not in "\n".join(s.view(SIZE))


def test_the_code_is_sanitized() -> None:
    s = state(rows(1))
    s.read_failed("x\x1b[2J‮", NOW)
    screen = "\n".join(s.view(SIZE))
    assert "\x1b" not in screen and "‮" not in screen


def test_a_first_read_that_failed_has_no_data_time() -> None:
    s = state([])
    s.read_failed("state_io", NOW)
    text = "\n".join(s.view(SIZE))
    assert "could not be read (state_io)" in text and "data from" not in text


def test_the_header_shows_the_age_of_the_last_read() -> None:
    s = state(rows(2))
    s.apply_snapshot(Snapshot(rows(2)), NOW)
    s.tick(NOW + timedelta(seconds=3))
    assert "read 3s ago" in s.view(SIZE)[0]
    s.tick(NOW + timedelta(minutes=5))
    assert "read 5m ago" in s.view(SIZE)[0]
    s.tick(NOW + timedelta(hours=3))
    assert "read 3h ago" in s.view(SIZE)[0]
    s.tick(NOW - timedelta(hours=1))  # a clock that went back
    assert "read 0s ago" in s.view(SIZE)[0]


# --- [changed] ----------------------------------------------------------------------------------


def test_changed_rows_are_marked_until_the_next_key() -> None:
    s = state(rows(3))
    s.apply_snapshot(Snapshot(rows(3)), NOW)
    again = rows(3)
    again[1] = row(2, title="edited")
    again.append(row(4))
    s.apply_snapshot(Snapshot(again), LATER)
    assert s.changed == {"jira:PROJ-2", "jira:PROJ-4"}
    screen = s.view(SIZE)
    assert sum("[changed]" in line for line in screen) == 2
    assert "2 items changed" in "\n".join(screen)
    s.handle("j", SIZE)
    assert s.changed == set() and "[changed]" not in "\n".join(s.view(SIZE))


def test_an_unchanged_refresh_marks_nothing_and_the_first_read_marks_nothing() -> None:
    s = state(rows(3))
    s.apply_snapshot(Snapshot(rows(3)), NOW)
    assert s.changed == set()
    s.apply_snapshot(Snapshot(rows(3)), LATER)
    assert s.changed == set()


def test_changed_is_text_at_every_width() -> None:
    s = state(rows(3))
    again = rows(3)
    again[0] = row(1, title="edited")
    s.apply_snapshot(Snapshot(again), LATER)
    for width in range(MIN_WIDTH, 200, 7):
        screen = s.view((width, 24))
        assert width_ok(screen, width)
        assert any("changed" in line for line in screen)


# --- empty states -------------------------------------------------------------------------------


def test_an_empty_store_has_its_message() -> None:
    s = state([])
    s.apply_snapshot(Snapshot([], total=0), NOW)
    assert "No work items. Start one with `ticket-work start`." in "\n".join(s.view(SIZE))


def test_an_empty_result_counts_what_the_query_and_the_age_rule_hid() -> None:
    s = state([], query_text="phase = 'x'")
    s.apply_snapshot(Snapshot([], total=9, hidden_by_age=3, hidden_by_query=6), NOW)
    text = " ".join(s.view(SIZE))
    assert "6 items hidden by the query and 3 by the age rule" in text
    assert "`a` shows finished items" in text
    assert "phase = 'x'" in text  # the query is shown


def test_the_counts_use_the_wording_of_the_interface_at_every_count() -> None:
    s = state([])
    s.apply_snapshot(Snapshot([], total=1, hidden_by_age=1, hidden_by_query=0), NOW)
    text = " ".join(s.view(SIZE))
    assert "0 items hidden by the query and 1 by the age rule" in text
    s.apply_snapshot(Snapshot([], total=3, hidden_by_age=1, hidden_by_query=1), NOW)
    assert "1 items hidden by the query and 1 by the age rule" in " ".join(s.view(SIZE))


def test_an_empty_result_message_is_sanitized_and_fits() -> None:
    s = state([], query_text="[@click=x]\x1b[2J " + "y" * 600)
    s.apply_snapshot(Snapshot([], total=2, hidden_by_age=0, hidden_by_query=2), NOW)
    for size in [(40, 10), (60, 12), (200, 60)]:
        screen = s.view(size)
        assert width_ok(screen, size[0]) and len(screen) <= size[1]
        assert not any(CONTROL.search(line) for line in screen)


def test_the_stage_3_message_without_counts_is_kept() -> None:
    assert "No work items match the query" in "\n".join(state([], query_text="x = 1").view(SIZE))


# --- --focus ------------------------------------------------------------------------------------


def focus_state(kind: str, work_id: str | None = None, **kw: Any) -> tuple[State, list[Any]]:
    s = state([], focus="PROJ-3")
    effects = s.apply_snapshot(Snapshot(rows(5), focus=Focus(kind, work_id, **kw)), NOW)
    return s, effects


def test_focus_selects_the_item_and_opens_its_detail() -> None:
    s, effects = focus_state("found", "jira:PROJ-3")
    assert s.selected_id == "jira:PROJ-3" and s.pane_open
    assert effects == [ReadDetail("jira:PROJ-3")]
    assert any(">" in line and "PROJ-3" in line for line in s.view(SIZE))


def test_focus_is_applied_once_not_on_every_refresh() -> None:
    s, _ = focus_state("found", "jira:PROJ-3")
    s.handle("escape", SIZE)
    s.handle("j", SIZE)
    s.apply_snapshot(Snapshot(rows(5), focus=Focus("found", "jira:PROJ-3")), LATER)
    assert not s.pane_open and s.selected_id == "jira:PROJ-4"


def test_focus_waits_for_a_successful_read() -> None:
    s = state([], focus="PROJ-3")
    s.read_failed("state_io", NOW)
    s.apply_snapshot(Snapshot(rows(5), focus=Focus("found", "jira:PROJ-3")), LATER)
    assert s.selected_id == "jira:PROJ-3" and s.pane_open


@pytest.mark.parametrize(
    ("kind", "work_id", "extra", "expected"),
    [
        ("none", None, {}, "no work item matches PROJ-3"),
        ("found", "jira:PROJ-77", {}, "PROJ-3 is not listed"),
        ("ambiguous", None, {"candidates": ("a:PROJ-3", "b:PROJ-3")}, "a:PROJ-3, b:PROJ-3"),
    ],
)
def test_a_focus_that_cannot_be_shown_leaves_the_selection_and_a_notice(
    kind: str, work_id: str | None, extra: dict[str, Any], expected: str
) -> None:
    s, effects = focus_state(kind, work_id, **extra)
    assert effects == [] and s.index == 0 and not s.pane_open
    assert expected in s.status
    assert expected in "\n".join(s.view((200, 30)))
    s.handle("j", SIZE)
    assert expected not in s.status  # the notice lasts until the next key


def test_a_hostile_focus_text_is_sanitized_in_the_notice() -> None:
    s = state([], focus="K-1\x1b[2J‮")
    s.apply_snapshot(Snapshot(rows(2), focus=Focus("none")), NOW)
    assert "\x1b" not in s.status and "‮" not in s.status


# --- layout -------------------------------------------------------------------------------------


def test_wide_terminals_show_the_pane_next_to_the_list() -> None:
    s = opened(30, (100, 24))
    s.apply_detail("jira:PROJ-1", full(1), None)
    screen = s.view((100, 24))
    body = [line for line in screen if " | " in line]
    assert len(body) >= 10
    assert any("PROJ-2" in line and "Facts" not in line for line in screen)  # the list shows
    assert any("detail: jira:PROJ-1" in line for line in screen)
    left = screen[1].split(" | ")[0]
    assert cells.cell_len(left) >= 50


def test_narrow_terminals_replace_the_list_with_the_pane() -> None:
    s = opened(30, (99, 24))
    s.apply_detail("jira:PROJ-1", full(1), None)
    screen = s.view((99, 24))
    assert not any(" | " in line for line in screen)
    assert any("detail: jira:PROJ-1" in line for line in screen)
    assert not any("PROJ-2" in line for line in screen)
    s.handle("escape", (99, 24))
    assert any("PROJ-2" in line for line in s.view((99, 24)))


def test_the_selected_row_is_the_cursor_in_the_list_part_only() -> None:
    s = opened(10, (120, 24))
    screen = s.view_state((120, 24))
    assert screen.cursor is not None and screen.cursor_chars is not None
    line = screen.lines[screen.cursor]
    assert line.startswith(">") and " | " in line[screen.cursor_chars :]
    assert state(rows(3)).view_state((120, 24)).cursor_chars is None


@pytest.mark.parametrize("hostile", HOSTILE_TITLES)
def test_hostile_text_in_the_pane_is_plain_sanitized_text(hostile: str) -> None:
    s = state([row(1, title=hostile)])
    s.handle("enter", (100, 24))
    s.apply_detail(
        "jira:PROJ-1",
        full(1, title=hostile, last_report={"status": hostile, "summary": hostile}),
        None,
    )
    for size in [(100, 24), (99, 24), (200, 60), (40, 10)]:
        screen = s.view(size)
        assert width_ok(screen, size[0]) and len(screen) <= size[1]
        for line in screen:
            assert not CONTROL.search(line) and not BIDI.search(line)
            assert "\n" not in line and "\x1b" not in line


def test_every_size_with_the_pane_open_draws_within_the_terminal() -> None:
    s = state([row(n, title=HOSTILE_TITLES[n % len(HOSTILE_TITLES)]) for n in range(1, 25)])
    s.handle("enter", (200, 60))
    s.apply_detail("jira:PROJ-1", full(1), None)
    for width in range(0, 201, 3):
        for height in range(0, 61, 3):
            screen = s.view((width, height))
            assert width_ok(screen, width), (width, height)
            assert len(screen) <= max(1, height)
            s.handle("j", (width, height))
            s.handle("2", (width, height))
            s.handle("end", (width, height))
            s.handle("2", (width, height))
            s.handle("home", (width, height))


def test_a_state_with_a_pane_never_leaves_the_scroll_out_of_range() -> None:
    s = opened(3)
    s.apply_detail("jira:PROJ-1", full(1), None)
    s.handle("end", SIZE)
    first = s.view(SIZE)
    s.handle("pgdn", SIZE)
    assert s.view(SIZE) == first  # clamped at the end
    assert 0 <= s.detail_top < 200


# --- round 1 of the review of the detail view ----------------------------------------------------


def test_set_rows_is_linear_in_the_rows() -> None:
    import time

    s = state(rows(3000))
    again = rows(3000)
    again[1500] = row(1501, title="edited")
    started = time.monotonic()
    s.apply_snapshot(Snapshot(again), LATER)
    assert time.monotonic() - started < 1.0  # it took seconds when each row scanned the list
    assert s.changed == {"jira:PROJ-1501"}


def test_wrap_cuts_a_huge_word_without_remeasuring_it() -> None:
    import time

    from ticket_work.browse import model

    started = time.monotonic()
    out = model._wrap("x" * 60_000, 10)
    assert time.monotonic() - started < 1.0
    assert len(out) == 6000 and all(len(line) == 10 for line in out)


def test_the_pane_lines_are_kept_until_something_they_depend_on_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ticket_work.browse import detail

    calls: list[int] = []
    real = detail.sections
    monkeypatch.setattr(detail, "sections", lambda *a: calls.append(1) or real(*a))
    s = opened()
    s.apply_detail("jira:PROJ-1", full(1), None)
    first = s.view(SIZE)
    assert s.view(SIZE) == first and s.view(SIZE) == first
    assert len(calls) == 1  # three draws, one build
    s.handle("2", SIZE)  # a section toggled
    s.view(SIZE)
    s.view((130, 30))  # a new width
    assert len(calls) == 3
    s.apply_detail("jira:PROJ-1", full(1, title="other"), None)
    assert "other" in "\n".join(s.view(SIZE))
    assert len(calls) == 4


def test_a_warning_does_not_hide_the_stale_or_changed_notes() -> None:
    s = state(rows(3), warning="the query was not applied: x")
    s.apply_snapshot(Snapshot(rows(3)), NOW)
    again = rows(3)
    again[0] = row(1, title="edited")
    s.apply_snapshot(Snapshot(again), LATER)
    s.read_failed("state_io", LATER)
    wide = s.view((300, 24))[-2]
    assert "[stale: state_io]" in wide and "1 item changed" in wide
    assert "the query was not applied: x" in wide
    narrow = s.view((MIN_WIDTH, 24))[-2]
    assert narrow.startswith("[stale: state_io]")  # first, so a cut keeps it


def test_a_warning_alone_and_changed_with_a_warning_show_both() -> None:
    s = state(rows(2), warning="w")
    assert s.view(SIZE)[-2].strip() == "w"
    s.apply_snapshot(Snapshot([row(1, title="x"), row(2)]), LATER)
    status = s.view(SIZE)[-2]
    assert "1 item changed" in status and status.rstrip().endswith("w")


def test_the_changed_note_shows_whole_from_60_columns() -> None:
    s = state(rows(3))
    again = rows(3)
    again[0] = row(1, title="edited")
    s.apply_snapshot(Snapshot(again), LATER)
    for width in range(60, 120):
        screen = s.view((width, 24))
        assert any("[changed]" in line for line in screen), width
        assert width_ok(screen, width)


def test_the_last_report_keeps_its_blank_lines_and_indentation() -> None:
    s = opened()
    summary = "first\n\n    indented line\nlast"
    s.apply_detail("jira:PROJ-1", full(1, last_report={"status": "ok", "summary": summary}), None)
    screen = s.view((60, 40))
    start = next(i for i, line in enumerate(screen) if "first" in line)
    assert screen[start + 1].strip() == ""  # the blank line is there
    assert screen[start + 2].startswith(" " * 8 + "indented line")  # 2 + 2 + 4 spaces kept
    assert "last" in screen[start + 3]


def test_the_more_lines_note_counts_the_blank_lines_too() -> None:
    from ticket_work.browse import detail

    summary = "\n".join("" if n % 2 else f"l{n}" for n in range(30))
    lines = detail.sections({}, full(1, last_report={"status": "s", "summary": summary}))[4].lines
    assert "  ... 10 more lines" in lines
    assert sum(1 for line in lines if line == "  ") >= 9
