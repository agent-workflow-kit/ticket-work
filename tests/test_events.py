"""Event derivation: once-per-item keys and the scenarios of the status map."""

from __future__ import annotations

import hashlib
import random

import pytest

from ticket_work.events import (
    EVENT_NAMES,
    PR_EVENT_ORDER,
    AgentFacts,
    ArtifactPr,
    Event,
    PrFact,
    agent_condition,
    agent_events,
    due_events,
    merge_wait,
    pr_events,
    pr_set_key,
    started_event,
    stopped_event,
)
from ticket_work.statusmap import evaluate_due, status_map_from_config


def pr(pr_id: str, state: str = "open", draft: bool = False, **kw: bool) -> PrFact:
    return PrFact(pr_id, state, draft, **kw)


def names(events: tuple[Event, ...]) -> list[str]:
    return [e.name for e in events]


def sha16(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


# ----------------------------------------------------------------------------------------------
# Keys


def test_started_key_is_16_hex_of_the_run_token_hash() -> None:
    assert started_event("tok").key == sha16("tok")
    assert started_event("tok") != started_event("tok2")  # once per start attempt


def test_stopped_is_once() -> None:
    assert stopped_event() == Event("stopped", "once")


def test_pr_set_key_is_sorted_and_comma_joined() -> None:
    assert pr_set_key(["b", "a"]) == sha16("a,b") == pr_set_key(["a", "b"])
    assert pr_set_key(["a,b"]) == sha16("a,b")  # the join is not injective; pr_ids are opaque


# ----------------------------------------------------------------------------------------------
# Pull request events


def test_no_pull_request_no_event() -> None:
    assert pr_events([], True) == ()


def test_draft_opened_fires_opened_only() -> None:
    assert names(pr_events([pr("1", draft=True)], True)) == ["pr_opened"]


def test_ready_open_fires_opened_and_ready() -> None:
    assert names(pr_events([pr("1")], True)) == ["pr_opened", "pr_ready"]


def test_closed_ready_flag_does_not_fire_ready_but_fires_closed_unmerged() -> None:
    events = pr_events([pr("1", "closed")], True)
    assert names(events) == ["pr_opened", "pr_closed_unmerged"]
    assert events[1].key == pr_set_key(["1"])


def test_opened_and_merged_in_one_sync() -> None:
    events = pr_events([pr("1", "merged", landed=True)], True)
    assert names(events) == ["pr_opened", "pr_ready", "pr_merged"]
    assert events[2].key == pr_set_key(["1"])


def test_merged_draft_is_not_ready() -> None:
    assert "pr_ready" not in names(pr_events([pr("1", "merged", draft=True, landed=True)], True))


def test_merged_waits_for_the_agent_condition() -> None:
    facts = [pr("1", "merged", landed=True)]
    assert "pr_merged" not in names(pr_events(facts, False))
    assert merge_wait(facts, False) == "agent_unfinished"


def test_merged_not_landed_does_not_fire() -> None:
    facts = [pr("1", "merged")]
    assert "pr_merged" not in names(pr_events(facts, True))
    assert merge_wait(facts, True) == "not_landed"


def test_merged_with_another_open_waits() -> None:
    facts = [pr("1", "merged", landed=True), pr("2")]
    assert "pr_merged" not in names(pr_events(facts, True))
    assert merge_wait(facts, True) == "others_open"


def test_merge_wait_none_without_merge_or_when_condition_holds() -> None:
    assert merge_wait([pr("1")], False) is None
    assert merge_wait([pr("1", "merged", landed=True)], True) is None
    assert merge_wait([], True) is None


def test_merge_wait_precedence() -> None:
    both = [pr("1", "merged"), pr("2")]
    assert merge_wait(both, False) == "not_landed"
    assert merge_wait([pr("1", "merged", landed=True), pr("2")], False) == "others_open"


def test_merged_landed_and_merged_not_landed_fires_with_the_whole_merged_set() -> None:
    facts = [pr("1", "merged", landed=True), pr("2", "merged")]
    assert merge_wait(facts, True) is None
    merged = [e for e in pr_events(facts, True) if e.name == "pr_merged"]
    assert [e.key for e in merged] == [pr_set_key(["1", "2"])]


def test_closed_with_a_merged_one_is_merged_not_closed_unmerged() -> None:
    facts = [pr("1", "closed"), pr("2", "merged", landed=True)]
    got = pr_events(facts, True)
    assert "pr_closed_unmerged" not in names(got)
    assert [e.key for e in got if e.name == "pr_merged"] == [pr_set_key(["2"])]


def test_closed_unmerged_needs_every_counting_pr_closed() -> None:
    assert "pr_closed_unmerged" not in names(pr_events([pr("1", "closed"), pr("2")], True))
    assert pr_events([pr("2", "closed"), pr("1", "closed")], True)[-1].key == pr_set_key(["1", "2"])


def test_a_pr_that_does_not_count_drives_nothing() -> None:
    assert pr_events([pr("1", "merged", counts=False, landed=True)], True) == ()
    both = [pr("1", "merged", landed=True), pr("2", counts=False)]
    assert "pr_merged" in names(pr_events(both, True))  # the open one does not count


@pytest.mark.parametrize(
    "fact",
    [
        PrFact("", "open", False),
        PrFact("1", "weird", False),
        PrFact("1", "open", False, counts="yes"),  # type: ignore[arg-type]
        PrFact(None, "open", False),  # type: ignore[arg-type]
        "not a fact",
    ],
)
def test_unreadable_facts_drive_nothing(fact: object) -> None:
    assert pr_events([fact], True) == ()  # type: ignore[list-item]


BAD_FACTS = [
    PrFact("", "open", False),
    PrFact("2", "Open", False),  # wrong case
    PrFact("2", "weird", False),
    PrFact("2", ["open"], False),  # type: ignore[arg-type]
    PrFact("2", {"a": 1}, False),  # type: ignore[arg-type]
    PrFact("2", "open", False, counts="yes"),  # type: ignore[arg-type]
    PrFact("2", "open", False, counts=[1]),  # type: ignore[arg-type]
    PrFact(None, "open", False),  # type: ignore[arg-type]
    PrFact(["x"], "open", False),  # type: ignore[arg-type]
    "not a fact",
]


@pytest.mark.parametrize("bad", BAD_FACTS)
def test_an_unreadable_pr_blocks_terminal_events_of_the_readable_ones(bad: object) -> None:
    facts = [pr("1", "merged", landed=True), bad]
    assert pr_events(facts, True) == ()  # type: ignore[arg-type]
    assert merge_wait(facts, True) == "others_open"  # type: ignore[arg-type]
    closed = [pr("1", "closed"), bad]
    assert pr_events(closed, True) == ()  # type: ignore[arg-type]


def test_conflicting_duplicate_pr_ids_block_terminal_events() -> None:
    facts = [pr("1", "merged", landed=True), pr("1", "open")]
    assert pr_events(facts, True) == ()
    assert merge_wait(facts, True) == "others_open"
    assert pr_events([pr("1", "closed"), pr("1", "merged", landed=True)], True) == ()


def test_pr_that_does_not_count_for_sure_is_ignored_even_with_unreadable_state() -> None:
    facts = [pr("1", "merged", landed=True), pr("2", "weird", counts=False)]
    assert "pr_merged" in names(pr_events(facts, True))
    assert merge_wait(facts, True) is None
    assert "pr_merged" in names(
        pr_events([pr("1", "merged", landed=True), pr("2", counts=False)], True)
    )


@pytest.mark.parametrize("state", ["weird", None, ["open"]])
def test_counting_pr_with_unreadable_state_still_blocks(state: object) -> None:
    facts = [pr("1", "merged", landed=True), PrFact("2", state, False, counts=True)]  # type: ignore[arg-type]
    assert pr_events(facts, True) == ()
    assert merge_wait(facts, True) == "others_open"


def test_pr_with_non_bool_counts_and_bad_state_blocks() -> None:
    facts = [pr("1", "merged", landed=True), PrFact("2", "weird", False, counts="no")]  # type: ignore[arg-type]
    assert pr_events(facts, True) == ()


@pytest.mark.parametrize("prs", [None, 5, "ab", {"a": 1}])
def test_non_sequence_artifact_prs_is_unsettled(prs: object) -> None:
    assert not agent_condition(finished(prs))  # type: ignore[arg-type]


def test_unhashable_agent_values_do_not_crash() -> None:
    assert agent_events(AgentFacts(agent_id="a", run="1", attention=["failed"])) == ()  # type: ignore[arg-type]
    assert agent_events(AgentFacts(agent_id="a", run="1", attention={"x": 1})) == ()  # type: ignore[arg-type]
    assert not agent_condition(finished(("junk", None)))  # type: ignore[arg-type]
    assert not agent_condition(finished((ArtifactPr("linked", "merged"), 5)))  # type: ignore[arg-type]


def test_non_bool_draft_is_not_ready() -> None:
    assert names(pr_events([PrFact("1", "open", "no")], True)) == ["pr_opened"]  # type: ignore[arg-type]


def test_duplicate_pr_ids_are_counted_once() -> None:
    got = pr_events([pr("1", "merged", landed=True), pr("1", "merged", landed=True)], True)
    assert [e.key for e in got if e.name == "pr_merged"] == [pr_set_key(["1"])]


# ----------------------------------------------------------------------------------------------
# Once per item


def test_recorded_events_are_not_due() -> None:
    current = pr_events([pr("1")], True)
    recorded = {("pr_opened", "once")}
    assert names(due_events(current, recorded)) == ["pr_ready"]


def test_second_linked_pull_request_does_not_refire_pr_opened() -> None:
    first = pr_events([pr("1", draft=True)], True)
    recorded = {e.ident for e in first}
    second = pr_events([pr("1", draft=True), pr("2", draft=True)], True)
    assert due_events(second, recorded) == ()


def test_second_pull_request_merging_later_is_a_new_pr_merged_key() -> None:
    first = pr_events([pr("1", "merged", landed=True)], True)
    recorded = {e.ident for e in first}
    later = pr_events([pr("1", "merged", landed=True), pr("2", "merged", landed=True)], True)
    assert [(e.name, e.key) for e in due_events(later, recorded)] == [
        ("pr_merged", pr_set_key(["1", "2"]))
    ]


def test_due_events_checks_a_list_of_recorded_idents_in_one_pass() -> None:
    class Counting(list):  # type: ignore[type-arg]
        calls = 0

        def __contains__(self, item: object) -> bool:
            Counting.calls += 1
            return super().__contains__(item)

    current = pr_events([pr("1", "merged", landed=True)], True)
    recorded = Counting([("pr_opened", "once")])
    got = due_events(current, recorded)
    assert names(got) == ["pr_ready", "pr_merged"]
    assert Counting.calls == 0  # copied once into a set, never probed per event


def test_canonical_event_order_puts_started_before_the_pull_request_events() -> None:
    assert EVENT_NAMES.index("started") < EVENT_NAMES.index("pr_opened")
    assert [n for n in EVENT_NAMES if n in PR_EVENT_ORDER] == list(PR_EVENT_ORDER)


def test_draft_then_ready_fires_ready_later() -> None:
    recorded = {e.ident for e in pr_events([pr("1", draft=True)], True)}
    assert names(due_events(pr_events([pr("1")], True), recorded)) == ["pr_ready"]


def test_reopened_after_closed_unmerged_has_the_same_key_when_closed_again() -> None:
    closed = pr_events([pr("1", "closed")], True)
    recorded = {e.ident for e in closed}
    reopened = pr_events([pr("1", "open")], True)
    assert [e.name for e in due_events(reopened, recorded)] == ["pr_ready"]
    recorded |= {e.ident for e in reopened}
    again = pr_events([pr("1", "closed")], True)
    assert due_events(again, recorded) == ()  # the same key as the first closed run


# ----------------------------------------------------------------------------------------------
# Agent condition and agent events


def test_agent_condition_torn_down() -> None:
    assert agent_condition(AgentFacts(agent_id="a", torn_down=True))


def test_agent_condition_no_agent_and_adoption_none() -> None:
    assert agent_condition(AgentFacts(adoption="none"))
    assert not agent_condition(AgentFacts(adoption="unknown"))
    assert not agent_condition(AgentFacts())
    assert not agent_condition(AgentFacts(adoption="adopted"))


@pytest.mark.parametrize(
    "facts",
    [
        AgentFacts(torn_down=True, agent_id="a", job_active=True),
        AgentFacts(torn_down=True, agent_id="a", agent_missing=True),
        AgentFacts(adoption="none", job_active=True),
        AgentFacts(agent_id="a", torn_down=True, adoption="unknown"),
    ],
)
def test_agent_condition_blockers_win(facts: AgentFacts) -> None:
    assert not agent_condition(facts)


def finished(prs: tuple[ArtifactPr, ...], **kw: object) -> AgentFacts:
    base = {
        "agent_id": "a",
        "live": False,
        "last_outcome": "done",
        "artifact_valid": True,
        "artifact_prs": prs,
    }
    return AgentFacts(**{**base, **kw})  # type: ignore[arg-type]


def test_agent_condition_finished_agent_with_settled_artifact() -> None:
    settled = (
        ArtifactPr("linked", "merged"),
        ArtifactPr("linked", "closed"),
        ArtifactPr("rejected"),
        ArtifactPr("unverified", link_ignored=True),
    )
    assert agent_condition(finished(settled))
    assert agent_condition(finished(()))


@pytest.mark.parametrize(
    "facts",
    [
        finished((ArtifactPr("linked", "open"),)),
        finished((ArtifactPr("unverified"),)),
        finished((ArtifactPr("linked", None),)),
        finished((ArtifactPr("mystery", "merged"),)),
        finished((), live=True),
        finished((), last_outcome="failed"),
        finished((), last_outcome=None),
        finished((), artifact_valid=False),
    ],
)
def test_agent_condition_unsettled(facts: AgentFacts) -> None:
    assert not agent_condition(facts)


def test_agent_events_by_attention() -> None:
    for attention in ("blocked", "escalated"):
        assert agent_events(AgentFacts(agent_id="ag", run="2", attention=attention)) == (
            Event("agent_blocked", "ag:2"),
        )
    for attention in ("failed", "timeout", "lost", "unreported"):
        assert agent_events(AgentFacts(agent_id="ag", run="2", attention=attention)) == (
            Event("agent_failed", "ag:2"),
        )


def test_agent_failed_on_invalid_artifact() -> None:
    assert names(agent_events(AgentFacts(agent_id="ag", run="1", artifact_problem=True))) == [
        "agent_failed"
    ]


def test_launch_failed_counts_only_when_working_or_in_review() -> None:
    facts = AgentFacts(agent_id="ag", run="1", attention="launch_failed")
    assert agent_events(facts, "starting") == ()
    assert agent_events(facts) == ()
    assert names(agent_events(facts, "working")) == ["agent_failed"]
    assert names(agent_events(facts, "in_review")) == ["agent_failed"]


def test_agent_events_need_an_id_and_a_run_and_a_known_attention() -> None:
    assert agent_events(AgentFacts(run="1", attention="failed")) == ()
    assert agent_events(AgentFacts(agent_id="a", attention="failed")) == ()
    assert agent_events(AgentFacts(agent_id="a", run="", attention="failed")) == ()
    assert agent_events(AgentFacts(agent_id="a", run="1", attention="session_missing")) == ()
    assert agent_events(AgentFacts(agent_id="a", run="1")) == ()


# ----------------------------------------------------------------------------------------------
# Scenarios through the status map

MAP = {
    "pr_opened": {"to": "Review", "from": ["Doing"]},
    "pr_merged": {"to": "Done", "from": ["Review"], "resolution": "Fixed"},
}


def test_scenario_opened_and_merged_between_two_syncs_moves_the_ticket_once() -> None:
    smap = status_map_from_config("main", MAP)
    due = due_events(pr_events([pr("1", "merged", landed=True)], True), set())
    result = evaluate_due(smap, due, "Doing")
    applied = [e for e in result if e.apply]
    assert [e.event.name for e in applied] == ["pr_merged"]
    assert {e.event.name: e.skip_reason for e in result if not e.apply} == {
        "pr_opened": "caught_up",
        "pr_ready": "caught_up",
    }


def test_scenario_second_pr_does_not_move_the_ticket_again() -> None:
    smap = status_map_from_config("main", MAP)
    recorded = {e.ident for e in pr_events([pr("1", draft=True)], True)}
    again = due_events(pr_events([pr("1", draft=True), pr("2")], True), recorded)
    assert names(again) == ["pr_ready"]
    assert evaluate_due(smap, again, "Review")[0].skip_reason == "no_rule"


def test_property_every_event_is_due_exactly_once() -> None:
    """Each current event ends recorded and is due only if it was not recorded before."""
    rng = random.Random(41)
    recorded: set[tuple[str, str]] = set()
    facts: list[PrFact] = []
    seen_merged = False
    for step in range(300):
        if facts and rng.random() < 0.5:
            i = rng.randrange(len(facts))
            f = facts[i]
            if f.state == "open":
                state = rng.choice(["open", "closed", "merged"])
                facts[i] = pr(f.pr_id, state, f.draft, landed=rng.random() < 0.7)
        elif len(facts) < 4:
            facts.append(pr(str(step), "open", rng.random() < 0.5))
        agent_ok = rng.random() < 0.7
        current = pr_events(facts, agent_ok)
        before = set(recorded)
        due = due_events(current, before)
        assert {e.ident for e in due} == {e.ident for e in current} - before
        assert len({e.ident for e in due}) == len(due)
        recorded |= {e.ident for e in due}
        assert {e.ident for e in current} <= recorded  # none lost
        assert due_events(current, recorded) == ()
        merged = [f for f in facts if f.state == "merged"]
        if (
            merged
            and any(f.landed for f in merged)
            and not any(f.state == "open" for f in facts)
            and agent_ok
        ):
            seen_merged = True
            assert ("pr_merged", pr_set_key(f.pr_id for f in merged)) in recorded
    assert seen_merged  # the seeded run does reach a merge
