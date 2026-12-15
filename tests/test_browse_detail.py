"""The detail pane's content: the output of ``show`` as five sections, painted from the list row
first and filled from the ``show`` object. Pure; runs without the extra."""

from __future__ import annotations

import re
from typing import Any

import pytest

from tests.test_browse_model import BIDI, CONTROL, HOSTILE_TITLES, row
from ticket_work.browse import detail

TITLES = ["Facts", "Pull requests", "Attention", "Pending", "Events"]


def item(**fields: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": "jira:PROJ-1",
        "site": "jira",
        "key": "PROJ-1",
        "requested_keys": [],
        "board": "main",
        "title": "the title",
        "phase": "working",
        "needs_attention": True,
        "attention": [
            {"reason": "pr_idle", "detail": {"days": 3}, "since": "2026-12-07T08:00:00Z"}
        ],
        "repo": "host/o/r",
        "branch": "feat/proj-1",
        "base": "main",
        "claim": {"state": "ok", "renewed_at": "r", "expires_at": "e"},
        "job": {"id": "job-1", "status": "running", "foreground": False},
        "agent": {"id": "ag-1", "status": "live", "needs_attention": None},
        "links": [
            {
                "pr": "host/o/r#1",
                "state": "linked",
                "tier": "claimed",
                "counts": True,
                "facts": {"state": "open"},
            }
        ],
        "pending": ["pd-aaaaaaaa"],
        "pending_records": [
            {
                "id": "pd-aaaaaaaa",
                "action": "transition",
                "status": "open",
                "expires": "2026-12-14T10:00:00Z",
                "summary": "move to review",
            }
        ],
        "cleanup": {"teardown": "not_needed", "claim": "held"},
        "merge_wait": "others_open",
        "last_report": {"status": "blocked", "summary": "need input\nline two"},
        "events": [
            {
                "event": "pr_opened",
                "event_key": "k1",
                "outcome": "applied",
                "reason": None,
                "ts": "2026-12-07T10:00:00Z",
            }
        ],
        "created": "2026-12-07T08:00:00Z",
        "updated": "2026-12-07T11:00:00Z",
        "lease_age_s": 12,
    }
    base.update(fields)
    return base


def text(sections: list[detail.Section]) -> str:
    return "\n".join(line for s in sections for line in s.lines)


def test_there_are_always_five_sections_in_order() -> None:
    assert [s.title for s in detail.sections(row(1), None)] == TITLES
    assert [s.title for s in detail.sections(row(1), item())] == TITLES
    assert [s.title for s in detail.sections({}, {})] == TITLES
    assert [s.title for s in detail.sections("junk", ["junk"])] == TITLES  # type: ignore[arg-type]


def test_the_full_detail_shows_what_show_prints() -> None:
    body = text(detail.sections(row(1), item()))
    for expected in [
        "jira:PROJ-1",
        "host/o/r",
        "feat/proj-1",
        "main",
        "running",
        "ag-1",
        "not_needed",
        "12s",
        "others_open",
        "host/o/r#1",
        "tier=claimed",
        "pr_idle",
        "pd-aaaaaaaa",
        "move to review",
        "pr_opened",
        "blocked",
        "need input",
        "line two",
    ]:
        assert expected in body, expected


def test_the_list_row_paints_first() -> None:
    painted = detail.sections(
        row(
            1, attention=["pr_idle"], prs=[{"pr": "host/o/r#1", "pr_state": "open", "counts": True}]
        ),
        None,
    )
    body = text(painted)
    assert "jira:PROJ-1" in body and "pr_idle" in body and "host/o/r#1" in body
    assert "reading" in painted[4].lines[0]  # events and the last report are not read yet


def test_empty_sections_say_none() -> None:
    sections = detail.sections(
        row(1), item(attention=[], links=[], pending_records=[], events=[], last_report=None)
    )
    by_title = {s.title: s.lines for s in sections}
    for title in ("Pull requests", "Attention", "Pending"):
        assert by_title[title] == ["none"]
    assert by_title["Events"] == ["none"]


def test_events_are_capped_at_twenty() -> None:
    events = [
        {"event": "e", "event_key": f"k{n}", "outcome": "applied", "reason": None, "ts": "t"}
        for n in range(50)
    ]
    lines = detail.sections(row(1), item(events=events))[4].lines
    assert sum("k" in line for line in lines if line.startswith("t ")) == 20


def test_a_long_last_report_is_capped_and_marked() -> None:
    summary = "\n".join(f"line {n}" for n in range(500))
    lines = detail.sections(row(1), item(last_report={"status": "s", "summary": summary}))[4].lines
    assert len(lines) < 60
    assert any("more lines" in line for line in lines)


@pytest.mark.parametrize("hostile", HOSTILE_TITLES)
def test_every_untrusted_field_is_sanitized(hostile: str) -> None:
    value = hostile
    full = item(
        title=value,
        board=value,
        repo=value,
        branch=value,
        base=value,
        merge_wait=value,
        attention=[{"reason": value, "detail": {"x": value}, "since": value}],
        links=[
            {"pr": value, "state": value, "tier": value, "counts": True, "facts": {"state": value}}
        ],
        pending_records=[
            {"id": value, "action": value, "status": value, "expires": value, "summary": value}
        ],
        last_report={"status": value, "summary": value},
        events=[
            {"event": value, "event_key": value, "outcome": value, "reason": value, "ts": value}
        ],
        job={"id": value, "status": value, "foreground": False},
        agent={"id": value, "status": value, "needs_attention": value},
        cleanup={"teardown": value, "claim": value},
        claim={"state": value, "renewed_at": value, "expires_at": value},
    )
    for source in (detail.sections(row(1, title=value), None), detail.sections(row(1), full)):
        for section in source:
            for line in section.lines:
                assert not CONTROL.search(line) and not BIDI.search(line), (section.title, line)
                assert "\n" not in line and "\r" not in line and "\x1b" not in line
                assert len(line) <= 1024


def test_markup_is_kept_as_plain_text() -> None:
    title = "[@click=app.quit]x[/]"
    assert title in text(detail.sections(row(1, title=title), item(title=title)))


@pytest.mark.parametrize(
    "broken",
    [
        None,
        {},
        {"links": "x", "events": 3, "attention": None, "pending_records": {"a": 1}},
        {"links": [None, 1, "x"], "events": [None], "attention": [7], "pending_records": [[]]},
        {"job": "running", "agent": [], "claim": 4, "cleanup": None, "last_report": "text"},
        {"last_report": {"summary": None, "status": None}},
        {"events": [{"ts": None}], "lease_age_s": "x"},
    ],
)
def test_a_malformed_object_never_raises(broken: Any) -> None:
    sections = detail.sections(row(1), broken)
    assert [s.title for s in sections] == TITLES
    assert all(isinstance(line, str) for s in sections for line in s.lines)


def test_no_line_holds_a_raw_newline_or_markup_parse() -> None:
    lines = [line for s in detail.sections(row(1), item()) for line in s.lines]
    assert all(not re.search(r"[\r\n]", line) for line in lines)


def test_a_field_of_an_unexpected_type_is_skipped_not_printed() -> None:
    odd = [{"x": 1}, ["a"], True, None]
    for value in odd:
        lines = detail.sections(
            row(1),
            item(
                title=value,
                phase=value,
                merge_wait=value,
                requested_keys=[value],
                attention=[{"reason": value, "since": value, "detail": None}],
            ),
        )
        text = "\n".join(line for section in lines for line in section.lines)
        assert "title:" not in text and "merge wait:" not in text, value
        assert "{" not in text and "[" not in text and "True" not in text, value


def test_a_huge_nested_value_is_bounded_before_it_is_cut() -> None:
    import time

    deep: Any = "end"
    for _ in range(5000):
        deep = {"k": deep}
    wide = {f"key{n}": n for n in range(200_000)}
    big = {"wide": wide, "deep": deep, "text": "y" * 5_000_000, "list": list(range(500_000))}
    started = time.monotonic()
    sections = detail.sections(
        row(1),
        item(attention=[{"reason": "r", "since": "s", "detail": big}], title={"a": wide}),
    )
    assert time.monotonic() - started < 2.0
    lines = sections[2].lines
    assert len(lines) == 1 and len(lines[0]) <= detail.LINE_LIMIT
    assert lines[0].startswith("r since s {")
