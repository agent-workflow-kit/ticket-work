"""Reading forgectl's pull request output: list items, ``show`` and the idle signal. Everything is
untrusted, so malformed values fail the whole answer (``BadOutput``) instead of being used."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from tests.helpers import validate_def
from ticket_work import prlist
from ticket_work.prlist import BadOutput

SAMPLES = Path(__file__).parent / "fakebin" / "samples" / "forgectl"


def sample(name: str) -> Any:
    return json.loads((SAMPLES / f"{name}.json").read_text(encoding="utf-8"))


def item(**over: Any) -> dict[str, Any]:
    base = copy.deepcopy(sample("prs/github-open")["items"][0])
    base.update(over)
    return base


def test_the_pinned_list_sample_parses() -> None:
    listing = prlist.parse_listing(sample("prs/github-open"))
    assert listing.complete is True
    assert [i.pr_id for i in listing.items] == [
        "PR_kwDOexample31",
        "PR_kwDOexample29",
        "PR_kwDOexample12",
    ]
    assert listing.items[2].is_fork is None  # the forge did not say: kept unknown


def test_facts_follow_the_closed_link_facts_schema() -> None:
    shown = prlist.parse_show(sample("show/github-merged"))
    facts = prlist.facts_of(shown, activity_at="2026-10-02T10:30:00Z")
    assert facts["merged_head_sha"] == "3f8a1c0d5e7b9a2c4d6e8f0a1b3c5d7e9f0a1b2c"
    assert facts["is_fork"] is False
    validate_def("link_facts", facts)


def test_an_unknown_fork_status_counts_as_a_fork() -> None:
    unknown = prlist.parse_listing(sample("prs/github-open")).items[2]
    assert prlist.facts_of(unknown, activity_at=None)["is_fork"] is True


@pytest.mark.parametrize(
    "bad",
    [
        {"pr_id": "x y"},
        {"pr_id": ""},
        {"pr_id": "a" * 129},
        {"pr": "-rf"},
        {"pr": "host/o/r#1\n--flag"},
        {"pr": None},
        {"repo": "host/o/r; rm"},
        {"repo_id": "r\x00"},
        {"state": "OPEN"},
        {"state": None},
        {"updated_at": "yesterday"},
        {"updated_at": "2026-10-02T08:30:00"},  # no time zone
        {"updated_at": None},
    ],
)
def test_a_malformed_list_item_fails_the_whole_listing(bad: dict[str, Any]) -> None:
    doc = sample("prs/github-open")
    doc["items"].append(item(**bad))
    with pytest.raises(BadOutput):
        prlist.parse_listing(doc)


@pytest.mark.parametrize(
    "doc",
    [
        None,
        [],
        "x",
        {"items": []},
        {"complete": True},
        {"items": {}, "complete": True},
        {"items": [], "complete": "true"},
        {"items": [1], "complete": True},
    ],
)
def test_a_listing_without_items_and_complete_is_bad_output(doc: Any) -> None:
    with pytest.raises(BadOutput):
        prlist.parse_listing(doc)


def test_too_many_items_are_refused() -> None:
    doc = {"items": [item(pr_id=f"p{n}") for n in range(prlist.MAX_ITEMS + 1)], "complete": True}
    with pytest.raises(BadOutput):
        prlist.parse_listing(doc)


def test_branch_and_sha_that_break_the_grammar_are_dropped_not_trusted() -> None:
    parsed = prlist.parse_item(
        item(head={"ref": "x\ny", "sha": "XYZ", "is_fork": False}, base={"ref": "-- evil"})
    )
    assert (parsed.head_ref, parsed.head_sha, parsed.base_ref) == (None, None, None)
    assert parsed.is_fork is False


def test_timestamps_with_offsets_and_fractions_are_normalized_to_utc() -> None:
    assert prlist.norm_ts("2026-10-02T10:30:00+02:00") == "2026-10-02T08:30:00Z"
    assert prlist.norm_ts("2026-10-02T08:30:00.123456789Z") == "2026-10-02T08:30:00Z"
    assert prlist.norm_ts("2026-13-02T08:30:00Z") is None
    assert prlist.norm_ts("2026-10-02T08:30:00Z" + "0" * 50) is None
    assert prlist.norm_ts(1234) is None


def test_the_merged_head_sha_is_kept_only_for_a_merged_pull_request() -> None:
    opened = prlist.parse_item(item(merged_head_sha="a" * 40))
    assert prlist.facts_of(opened, activity_at=None)["merged_head_sha"] is None


def test_newest_activity_ignores_null_and_unreadable_values() -> None:
    snap = {
        "head": {"pushed_at": "2026-10-01T00:00:00Z"},
        "reviews": [
            {"submitted_at": None},
            {"submitted_at": "junk"},
            {"submitted_at": "2026-10-03T00:00:00Z"},
        ],
        "ci": {"checks": [{"finished_at": "2026-10-02T00:00:00Z"}, "x", {"finished_at": None}]},
    }
    newest = prlist.newest_activity(snap)
    assert newest is not None and newest.isoformat().startswith("2026-10-03T00:00:00")
    assert prlist.newest_activity({}) is None
    with pytest.raises(BadOutput):
        prlist.newest_activity([])


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2026-10-02t08:30:00z", "2026-10-02T08:30:00Z"),
        ("2026-10-02T08:30:60Z", "2026-10-02T08:30:59Z"),
        ("2026-10-02T23:59:60.5+02:00", "2026-10-02T21:59:59Z"),
        ("0001-01-01T00:00:00Z", None),
        ("1969-12-31T23:59:59Z", None),
        ("2026-10-02T08:30:61Z", None),
    ],
)
def test_the_pinned_timestamp_pattern_is_accepted_and_sane_years_are_required(
    raw: str, expected: str | None
) -> None:
    assert prlist.norm_ts(raw) == expected


def test_a_list_item_with_a_lower_case_timestamp_still_parses() -> None:
    doc = sample("prs/github-open")
    doc["items"].append(item(updated_at="2026-10-02t08:30:60z"))
    assert prlist.parse_listing(doc).items[-1].updated_at == "2026-10-02T08:30:59Z"
