"""The pure parts of PR linking: reference normalization, the counting rule, the landing rule and
the tier classification (docs/interface.md, PR linking)."""

from __future__ import annotations

import pytest

from ticket_work.linking import (
    ChainLink,
    MergedLink,
    Work,
    classify,
    counting,
    landed_ids,
    normalize_ref,
)
from ticket_work.prlist import PrItem


def link(
    pr_id: str, head: str, base: str, *, manual: bool = False, fork: bool = False
) -> ChainLink:
    return ChainLink(pr_id, manual, head, base, fork)


# --- normalize_ref -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("https://Host.example/org/repo/pull/7", "host.example/org/repo#7"),
        (
            "https://host.example/g/sub/repo/-/merge_requests/12?x=1#note",
            "host.example/g/sub/repo#12",
        ),
        ("host.example/org/repo#007", "host.example/org/repo#7"),
        ("HOST.example:8443/org/repo#7", "host.example:8443/org/repo#7"),
    ],
)
def test_normalize_ref_accepts_urls_and_short_references(text: str, want: str) -> None:
    assert normalize_ref(text) == want


@pytest.mark.parametrize(
    "text",
    [
        "",
        "-n",
        "--flag#1",
        "host.example/org/repo#",
        "host.example/org/repo#1 2",
        "host.example/org/../repo#1",
        "https://user@host.example/org/repo/pull/1",
        "https://host.example/org/repo/pull/1\nx",
        "host.example/org/re\x1bpo#1",
        "host.example/" + "a/" * 400 + "r#1",
        "host.example/org/repo#" + "9" * 40,
        "é.example/org/repo#1",
        None,
        7,
    ],
)
def test_normalize_ref_refuses_everything_else(text: object) -> None:
    assert normalize_ref(text) is None


# --- counting ----------------------------------------------------------------------------------


def test_a_pull_request_onto_the_base_counts() -> None:
    assert counting([link("a", "f", "main")], "main") == {"a"}


def test_a_fork_never_counts_but_a_manual_link_always_does() -> None:
    assert counting([link("a", "f", "main", fork=True)], "main") == set()
    assert counting([link("a", "f", "other", fork=True, manual=True)], "main") == {"a"}


def test_a_stack_counts_through_the_chain_in_any_order() -> None:
    stack = [link("c", "h3", "h2"), link("b", "h2", "h1"), link("a", "h1", "main")]
    assert counting(stack, "main") == {"a", "b", "c"}


def test_a_chain_that_never_reaches_the_base_counts_nothing() -> None:
    cycle = [link("a", "h1", "h2"), link("b", "h2", "h1")]
    assert counting(cycle, "main") == set()
    assert counting([link("a", "f", "release")], "main") == set()
    assert counting([link("a", "f", "main")], None) == set()


def test_a_fork_does_not_serve_as_a_parent() -> None:
    chain = [link("a", "h1", "main", fork=True), link("b", "h2", "h1")]
    assert counting(chain, "main") == set()


def test_a_manual_link_can_be_the_parent_of_a_chain() -> None:
    chain = [link("a", "h1", "elsewhere", manual=True), link("b", "h2", "h1")]
    assert counting(chain, "main") == {"a", "b"}


def test_an_unknown_base_ref_never_counts() -> None:
    assert counting([ChainLink("a", False, "f", None, False)], "main") == set()


# --- landed ------------------------------------------------------------------------------------


def merged(pr_id: str, head: str, base: str, at: str | None, *, counts: bool = True) -> MergedLink:
    return MergedLink(pr_id, False, "merged", counts, head, base, at)


def test_a_merged_pull_request_onto_the_base_lands() -> None:
    assert landed_ids([merged("a", "f", "main", "2026-01-02T00:00:00Z")], "main") == {"a"}


def test_a_child_merged_before_its_parent_lands_with_it() -> None:
    chain = [
        merged("a", "h1", "main", "2026-01-03T00:00:00Z"),
        merged("b", "h2", "h1", "2026-01-02T00:00:00Z"),
    ]
    assert landed_ids(chain, "main") == {"a", "b"}


def test_a_merge_into_a_parent_after_the_parent_merged_does_not_land() -> None:
    chain = [
        merged("a", "h1", "main", "2026-01-02T00:00:00Z"),
        merged("b", "h2", "h1", "2026-01-03T00:00:00Z"),
    ]
    assert landed_ids(chain, "main") == {"a"}


def test_an_unknown_merge_time_never_lands_through_a_parent() -> None:
    chain = [merged("a", "h1", "main", "2026-01-03T00:00:00Z"), merged("b", "h2", "h1", None)]
    assert landed_ids(chain, "main") == {"a"}


def test_only_merged_counting_pull_requests_land_and_a_manual_merged_one_always_does() -> None:
    assert (
        landed_ids([merged("a", "f", "main", "2026-01-02T00:00:00Z", counts=False)], "main")
        == set()
    )
    opened = MergedLink("o", False, "open", True, "f", "main", None)
    assert landed_ids([opened], "main") == set()
    manual = MergedLink("m", True, "merged", False, "f", "x", None)
    assert landed_ids([manual], "main") == {"m"}


# --- classify ----------------------------------------------------------------------------------


def item(head: str | None, title: str | None = None) -> PrItem:
    return PrItem(
        pr="host/o/r#1",
        pr_id="P1",
        repo="host/o/r",
        repo_id="R",
        state="open",
        draft=False,
        head_ref=head,
        head_sha=None,
        base_ref="main",
        is_fork=False,
        created_at=None,
        updated_at="2026-12-07T11:00:00Z",
        title=title,
    )


def work(work_id: str, key: str, branch: str | None, *more: str) -> Work:
    return Work(
        id=work_id,
        key=key,
        keys=(key, *more),
        board="b",
        repo="host/o/r",
        branch=branch,
        base="main",
        created=None,
        phase="working",
        agent_id=None,
    )


def test_the_recorded_branch_is_checked_first_and_belongs_to_that_item_only() -> None:
    works = [work("s:A-1", "A-1", "feat/a-1-x"), work("s:B-2", "B-2", "feat/b-2")]
    verdict = classify(item("feat/a-1-x"), works)
    assert (verdict.tier, verdict.owners) == ("branch", ("s:A-1",))
    # the exact branch of A-1 mentions B-2 too: still A-1 only
    both = [work("s:A-1", "A-1", "feat/a-1-and-b-2"), work("s:B-2", "B-2", "feat/b-2")]
    assert classify(item("feat/a-1-and-b-2"), both).owners == ("s:A-1",)


def test_a_whole_token_key_in_the_branch_names_one_item() -> None:
    works = [work("s:A-1", "A-1", "x"), work("s:B-2", "B-2", "y")]
    assert classify(item("fix/a-1-login"), works).owners == ("s:A-1",)
    assert classify(item("fix/A-1/login"), works).owners == ("s:A-1",)


@pytest.mark.parametrize(
    "branch", ["fix/a-12", "fix/a-1_2", "fix/foo_a-1", "fix/a-1a", "fix/xa-1", "fix/a‑ 1"]
)
def test_a_look_alike_key_is_no_match(branch: str) -> None:
    assert classify(item(branch), [work("s:A-1", "A-1", "x")]).owners == ()


def test_two_items_in_one_branch_are_ambiguous_and_name_both() -> None:
    works = [work("s:A-1", "A-1", "x"), work("s:B-2", "B-2", "y")]
    verdict = classify(item("fix/a-1-b-2"), works)
    assert verdict.ambiguous and verdict.owners == ("s:A-1", "s:B-2") and verdict.tier == "branch"


def test_an_extra_key_of_the_item_matches() -> None:
    assert classify(item("fix/c-9"), [work("s:A-1", "A-1", "x", "C-9")]).owners == ("s:A-1",)


def test_the_title_only_makes_a_title_tier_match() -> None:
    verdict = classify(item("feature/other", "Fixes A-1."), [work("s:A-1", "A-1", "x")])
    assert (verdict.tier, verdict.owners) == ("title", ("s:A-1",))
    assert classify(item(None, "A-1: x"), [work("s:A-1", "A-1", "x")]).tier == "title"


def test_nothing_matches_nothing() -> None:
    verdict = classify(item("main", ""), [work("s:A-1", "A-1", None)])
    assert verdict.tier is None and verdict.owners == ()
    assert classify(item(None, None), []).owners == ()
