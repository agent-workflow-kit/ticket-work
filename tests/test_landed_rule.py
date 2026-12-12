"""The ``landed`` rule (docs/interface.md: PR linking, Events): a merged pull request landed when it
reached the base, directly or through the head of a merged, landed pull request that merged no
earlier than it did. Scenario tests of the forged chains and a property test over generated merge
chains (seeded, so a failure reproduces)."""

from __future__ import annotations

import random
from collections.abc import Sequence

from ticket_work.linking import MergedLink, landed_ids

BASE = "main"


def pr(
    pr_id: str,
    head: str,
    base: str,
    at: str | None,
    *,
    state: str = "merged",
    counts: bool = True,
    manual: bool = False,
) -> MergedLink:
    return MergedLink(pr_id, manual, state, counts, head, base, at)


# --- the scenarios of the issue ------------------------------------------------------------------


def test_a_closed_parent_never_lands_its_child() -> None:
    """The forged chain: Y was closed and never merged, X merged into Y's head."""
    y = pr("Y", "y-branch", BASE, None, state="closed")
    x = pr("X", "x-branch", "y-branch", "2026-12-07T10:00:00Z")
    assert landed_ids([y, x], BASE) == set()


def test_a_child_merged_before_its_parent_lands() -> None:
    y = pr("Y", "y-branch", BASE, "2026-12-07T11:00:00Z")
    x = pr("X", "x-branch", "y-branch", "2026-12-07T10:00:00Z")
    assert landed_ids([y, x], BASE) == {"X", "Y"}


def test_a_child_merged_into_a_parent_branch_after_the_parent_merged_does_not_land() -> None:
    y = pr("Y", "y-branch", BASE, "2026-12-07T10:00:00Z")
    x = pr("X", "x-branch", "y-branch", "2026-12-07T11:00:00Z")
    assert landed_ids([y, x], BASE) == {"Y"}


def test_two_merges_at_the_same_instant_land_the_child() -> None:
    y = pr("Y", "y-branch", BASE, "2026-12-07T10:00:00Z")
    x = pr("X", "x-branch", "y-branch", "2026-12-07T10:00:00Z")
    assert landed_ids([y, x], BASE) == {"X", "Y"}


def test_an_unknown_merge_time_never_lands_through_a_parent() -> None:
    y = pr("Y", "y-branch", BASE, "2026-12-07T11:00:00Z")
    unknown_child = pr("X", "x-branch", "y-branch", None)
    unknown_parent = pr("Z", "z-branch", BASE, None)
    leaf = pr("W", "w-branch", "z-branch", "2026-12-07T09:00:00Z")
    assert landed_ids([y, unknown_child, unknown_parent, leaf], BASE) == {"Y", "Z"}


def test_a_chain_of_three_lands_only_while_every_link_merged_in_order() -> None:
    a = pr("A", "a", BASE, "2026-12-07T12:00:00Z")
    b = pr("B", "b", "a", "2026-12-07T11:00:00Z")
    c = pr("C", "c", "b", "2026-12-07T10:00:00Z")
    assert landed_ids([a, b, c], BASE) == {"A", "B", "C"}
    late = pr("C", "c", "b", "2026-12-07T11:30:00Z")  # merged into B after B merged
    assert landed_ids([a, b, late], BASE) == {"A", "B"}


def test_a_merge_into_another_base_never_lands() -> None:
    other = pr("O", "o", "release", "2026-12-07T10:00:00Z")
    assert landed_ids([other], BASE) == set()


def test_a_cycle_of_branches_never_lands_without_a_root() -> None:
    a = pr("A", "a", "b", "2026-12-07T10:00:00Z")
    b = pr("B", "b", "a", "2026-12-07T10:00:00Z")
    assert landed_ids([a, b], BASE) == set()


def test_a_merged_manual_link_lands_whatever_its_base() -> None:
    manual = pr("M", "m", "elsewhere", "2026-12-07T10:00:00Z", counts=False, manual=True)
    assert landed_ids([manual], BASE) == {"M"}


# --- the property over generated merge chains ----------------------------------------------------


def _witnessed(link: MergedLink, landed: set[str], links: Sequence[MergedLink]) -> bool:
    """Whether some landed pull request merged into the head ``link`` merged into, no earlier."""
    return any(
        other.pr_id in landed
        and other.pr_id != link.pr_id
        and other.head_ref == link.base_ref
        and other.merged_at is not None
        and link.merged_at is not None
        and other.merged_at >= link.merged_at
        for other in links
        if other.state == "merged"
    )


def _generate(rng: random.Random) -> list[MergedLink]:
    names = ["main", "a", "b", "c", "d", "e"]
    stamps = [None] + [f"2026-12-07T{h:02d}:00:00Z" for h in range(8, 14)]
    out: list[MergedLink] = []
    for n in range(rng.randint(1, 7)):
        state = rng.choice(["merged", "merged", "merged", "closed", "open"])
        out.append(
            MergedLink(
                pr_id=f"P{n}",
                manual=rng.random() < 0.1,
                state=state,
                counts=rng.random() < 0.85,
                head_ref=rng.choice(names[1:]) if rng.random() < 0.95 else None,
                base_ref=rng.choice(names) if rng.random() < 0.95 else None,
                merged_at=rng.choice(stamps) if state == "merged" else None,
            )
        )
    return out


def test_property_landed_is_sound_and_complete_over_generated_chains() -> None:
    rng = random.Random(36)
    for _ in range(1500):
        links = _generate(rng)
        landed = landed_ids(links, BASE)
        by_id = {link.pr_id: link for link in links}
        assert landed <= {link.pr_id for link in links if link.state == "merged"}
        for pr_id in landed:
            link = by_id[pr_id]
            direct = link.manual or (link.counts and link.base_ref == BASE)
            through = link.counts and _witnessed(link, landed, links)
            assert direct or through, (links, landed)  # soundness: a witness for everything
        for link in links:  # completeness: nothing that has a landed witness is left out
            if link.state != "merged" or link.pr_id in landed:
                continue
            assert not link.manual
            assert not (link.counts and link.base_ref == BASE), (links, landed)
            assert not (
                link.counts and link.base_ref is not None and _witnessed(link, landed, links)
            )


def test_property_every_landed_pull_request_has_a_witness_chain_to_the_base() -> None:
    """No landed pull request is justified only by a cycle: following the witnesses reaches a
    pull request that merged into the base (or a manual link) without repeating one."""
    rng = random.Random(3636)
    for _ in range(1500):
        links = _generate(rng)
        landed = landed_ids(links, BASE)
        by_id = {link.pr_id: link for link in links}
        roots = {
            pr_id
            for pr_id in landed
            if by_id[pr_id].manual or (by_id[pr_id].counts and by_id[pr_id].base_ref == BASE)
        }
        reached = set(roots)
        changed = True
        while changed:  # an independent closure: grow from the roots only through witnesses
            changed = False
            for link in links:
                if link.pr_id in landed and link.pr_id not in reached:
                    if link.counts and any(
                        o.pr_id in reached
                        and o.pr_id != link.pr_id
                        and o.head_ref == link.base_ref
                        and o.merged_at is not None
                        and link.merged_at is not None
                        and o.merged_at >= link.merged_at
                        for o in links
                    ):
                        reached.add(link.pr_id)
                        changed = True
        assert reached == landed, (links, landed)


def test_property_removing_a_pull_request_never_lands_another() -> None:
    rng = random.Random(363)
    for _ in range(800):
        links = _generate(rng)
        landed = landed_ids(links, BASE)
        for drop in range(len(links)):
            fewer = [link for i, link in enumerate(links) if i != drop]
            assert landed_ids(fewer, BASE) <= landed


def test_property_a_pull_request_that_is_not_merged_never_lands() -> None:
    rng = random.Random(36363)
    for _ in range(800):
        links = _generate(rng)
        landed = landed_ids(links, BASE)
        for link in links:
            if link.state != "merged":
                assert link.pr_id not in landed


def test_property_the_order_of_the_pull_requests_does_not_matter() -> None:
    rng = random.Random(7)
    for _ in range(500):
        links = _generate(rng)
        shuffled = list(links)
        rng.shuffle(shuffled)
        assert landed_ids(links, BASE) == landed_ids(shuffled, BASE)
