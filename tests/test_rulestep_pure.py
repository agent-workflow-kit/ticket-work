"""The facts of the Rules step: which links drive events, the agent condition's inputs, the guard
chain and the multi-plan dialog text (docs/interface.md: Events, Status map, Confirmation
matrix)."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import pytest

from tests.storefix import add_item, add_link, open_store, setup_environment
from ticket_work import rulestep
from ticket_work.confirm import SyncPlan, render_sync_dialog
from ticket_work.events import AgentFacts, Event
from ticket_work.statusmap import Rule, effective_from, evaluate_with_chain, guard_passes

WORK = "s:K-1"


@pytest.fixture(autouse=True)
def environment(monkeypatch: pytest.MonkeyPatch) -> None:
    setup_environment(monkeypatch)


def facts(**over: Any) -> str:
    base: dict[str, Any] = {
        "state": "open",
        "draft": False,
        "head_sha": "a" * 40,
        "head_ref": "feat/k-1",
        "base_ref": "main",
        "is_fork": False,
        "merged_head_sha": None,
        "updated_at": "2026-12-07T11:00:00Z",
        "activity_at": "2026-12-07T11:00:00Z",
    }
    base.update(over)
    return json.dumps(base)


def rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    cursor = conn.execute("SELECT * FROM links ORDER BY pr_id")
    cursor.row_factory = sqlite3.Row
    return cursor.fetchall()


def item(conn: sqlite3.Connection) -> sqlite3.Row:
    return _row(conn, WORK)


# --- the guard chain -----------------------------------------------------------------------------


def rule(event: str, to: str, from_: tuple[str, ...] | None = None) -> Rule:
    return Rule(event=event, to=to, from_=from_, confirm="auto")


def test_effective_from_widens_through_the_caught_up_rules_latest_first() -> None:
    opened = rule("pr_opened", "In Review", ("In Progress",))
    ready = rule("pr_ready", "Ready", ("In Review",))
    merged = rule("pr_merged", "Done", ("Ready",))
    assert effective_from(merged, [opened, ready]) == ("Ready", "In Review", "In Progress")
    assert effective_from(merged, [ready, opened]) == ("Ready", "In Review")  # order matters
    assert effective_from(merged, []) == ("Ready",)


def test_effective_from_of_a_rule_without_a_guard_is_none() -> None:
    assert effective_from(rule("pr_merged", "Done"), [rule("pr_opened", "X", ("A",))]) is None


def test_a_caught_up_rule_without_from_adds_nothing() -> None:
    assert effective_from(rule("pr_merged", "Done", ("A",)), [rule("pr_opened", "A")]) == ("A",)


def test_guard_passes_agrees_with_effective_from() -> None:
    merged = rule("pr_merged", "Done", ("In Review",))
    chain = [rule("pr_opened", "In Review", ("In Progress",))]
    assert guard_passes(merged, chain, "In Progress")
    assert not guard_passes(merged, [], "In Progress")
    assert not guard_passes(merged, chain, None)
    assert not guard_passes(merged, chain, "")


def test_evaluate_with_chain_judges_one_event_like_the_catch_up_does() -> None:
    merged = rule("pr_merged", "Done", ("In Review",))
    chain = (rule("pr_opened", "In Review", ("In Progress",)),)
    event = Event("pr_merged", "k")
    assert evaluate_with_chain(merged, event, chain, "In Progress").apply
    assert evaluate_with_chain(merged, event, (), "In Progress").skip_reason == "from_mismatch"
    assert evaluate_with_chain(merged, event, (), "Done").already_at_target
    assert evaluate_with_chain(None, event, chain, "In Progress").skip_reason == "no_rule"
    never = Rule("pr_merged", "Done", ("In Review",), "never")
    assert evaluate_with_chain(never, event, chain, "In Review").skip_reason == "never"


# --- which links drive events --------------------------------------------------------------------


def test_only_linked_links_with_readable_facts_drive_events() -> None:
    with open_store() as store:
        add_item(store, WORK)
        add_link(store, WORK, "p1", state="linked", facts=facts(state="merged", base_ref="main"))
        add_link(store, WORK, "p2", state="candidate", facts=facts())
        add_link(store, WORK, "p3", state="ignored", facts=facts())
        add_link(store, WORK, "p4", state="missing", facts=facts())
        found = rulestep.pr_facts(rows(store.conn), "main")
    assert [(f.pr_id, f.state) for f in found] == [("p1", "merged")]


def test_a_linked_link_without_facts_cannot_be_read_and_blocks_every_event() -> None:
    with open_store() as store:
        add_item(store, WORK)
        add_link(store, WORK, "p1", state="linked", facts=facts(state="merged"))
        add_link(store, WORK, "p2", state="linked", facts=None)
        found = rulestep.pr_facts(rows(store.conn), "main")
        derived = rulestep.derive(store.conn, item(store.conn), rulestep.StepInputs(), {})
    assert {f.pr_id: f.state for f in found} == {"p1": "merged", "p2": "unknown"}
    assert derived.pr == ()  # an unreadable pull request might be open: nothing fires


@pytest.mark.parametrize("bad", [json.dumps("text"), "[]", json.dumps({"state": "weird"})])
def test_facts_that_do_not_parse_or_name_a_state_are_unreadable(bad: str) -> None:
    with open_store() as store:
        add_item(store, WORK)
        add_link(store, WORK, "p1", state="linked", facts=bad)
        found = rulestep.pr_facts(rows(store.conn), "main")
    assert [f.state for f in found] == ["unknown"]


def test_an_unknown_draft_flag_counts_as_a_draft() -> None:
    with open_store() as store:
        add_item(store, WORK)
        add_link(store, WORK, "p1", state="linked", facts=facts(draft="no"))
        (found,) = rulestep.pr_facts(rows(store.conn), "main")
    assert found.draft is True


def test_landed_follows_the_stored_merge_times_and_the_base() -> None:
    with open_store() as store:
        add_item(store, WORK)
        add_link(
            store,
            WORK,
            "y",
            state="linked",
            facts=facts(
                state="merged", head_ref="y", base_ref="main", merged_at="2026-12-07T11:00:00Z"
            ),
        )
        add_link(
            store,
            WORK,
            "x",
            state="linked",
            facts=facts(
                state="merged", head_ref="x", base_ref="y", merged_at="2026-12-07T10:00:00Z"
            ),
        )
        add_link(
            store,
            WORK,
            "w",
            state="linked",
            facts=facts(
                state="merged", head_ref="w", base_ref="y", merged_at="2026-12-07T11:30:00Z"
            ),
        )
        found = {f.pr_id: f.landed for f in rulestep.pr_facts(rows(store.conn), "main")}
    assert found == {"x": True, "y": True, "w": False}


# --- the agent facts -----------------------------------------------------------------------------


def test_a_torn_down_agent_does_not_block_through_the_attention_it_caused() -> None:
    with open_store() as store:
        add_item(store, WORK, agent=json.dumps({"id": "ag-1", "status": "parked"}))
        agent = AgentFacts(agent_id="ag-1", torn_down=True, agent_missing=True)
        view, known = rulestep.agent_view(
            item(store.conn), [], rulestep.StepInputs(agent=agent), {"agent_missing": "torn_down"}
        )
    assert known and view is not None and view.agent_missing is False and view.torn_down is True


def test_an_unknown_agent_blocks_through_agent_missing() -> None:
    with open_store() as store:
        add_item(store, WORK, agent=json.dumps({"id": "ag-1", "status": "parked"}))
        agent = AgentFacts(agent_id="ag-1")
        view, _ = rulestep.agent_view(
            item(store.conn),
            [],
            rulestep.StepInputs(agent=agent),
            {"agent_missing": "unknown_agent"},
        )
    assert view is not None and view.agent_missing is True


def test_an_agent_that_was_not_read_cannot_be_judged() -> None:
    with open_store() as store:
        add_item(store, WORK, agent=json.dumps({"id": "ag-1", "status": "parked"}))
        _, known = rulestep.agent_view(item(store.conn), [], rulestep.StepInputs(), {})
        add_item(store, "s:K-2", agent=None)
        none_found, known_none = rulestep.agent_view(
            _row(store.conn, "s:K-2"),
            [],
            rulestep.StepInputs(adoption="none"),
            {},
        )
        _, unknown = rulestep.agent_view(
            _row(store.conn, "s:K-2"), [], rulestep.StepInputs(adoption="unknown"), {}
        )
    assert known is False and unknown is False
    assert known_none is True and none_found is not None and none_found.adoption == "none"


def _row(conn: sqlite3.Connection, work_id: str) -> sqlite3.Row:
    cursor = conn.execute("SELECT * FROM work_items WHERE id = ?", (work_id,))
    cursor.row_factory = sqlite3.Row
    found = cursor.fetchone()
    assert found is not None
    return found


def test_the_job_is_active_unless_it_is_known_to_be_over() -> None:
    with open_store() as store:
        add_item(store, "s:A", job=None)
        add_item(
            store, "s:B", job=json.dumps({"id": "jb-1", "status": "running", "foreground": False})
        )
        add_item(
            store, "s:C", job=json.dumps({"id": "jb-1", "status": "failed", "foreground": False})
        )
        add_item(store, "s:D", job=json.dumps({"id": "jb-1", "foreground": False}))
        add_item(
            store,
            "s:E",
            job=json.dumps({"id": None, "pid": 1, "foreground": True, "status": "weird"}),
        )
        got = {w: rulestep.stored_job_active(_row(store.conn, f"s:{w}")) for w in "ABCDE"}
    assert got == {"A": False, "B": True, "C": False, "D": True, "E": True}


def test_artifact_prs_join_the_links_by_pr_id() -> None:
    artifact = json.dumps(
        {
            "prs": [
                {"url": "u1", "pr_id": "p1", "verdict": "linked"},
                {"url": "u2", "pr_id": "p2", "verdict": "linked"},
                {"url": "u3", "pr_id": None, "verdict": "rejected"},
                "junk",
            ],
            "branch": "b",
            "summary_sha256": "0" * 64,
        }
    )
    with open_store() as store:
        add_item(store, WORK, last_artifact=artifact)
        add_link(store, WORK, "p1", state="linked", facts=facts(state="merged"))
        add_link(store, WORK, "p2", state="ignored", facts=facts())
        got = rulestep.artifact_prs(item(store.conn), rows(store.conn))
    assert [(a.verdict, a.link_state, a.link_ignored) for a in got] == [
        ("linked", "merged", False),
        ("linked", None, True),
        ("rejected", None, False),
        ("unreadable", None, False),
    ]


# --- the multi-plan dialog text ------------------------------------------------------------------


def test_the_sync_dialog_lists_every_plan_and_ends_with_the_one_question() -> None:
    plans = [
        SyncPlan(
            "s:K-1",
            "K-1",
            "A title",
            "pr_merged",
            [{"step": "transition", "field": "status", "from": "In Review", "to": "Done"}],
        ),
        SyncPlan("s:K-2", "K-2", "Other", "pr_opened"),
    ]
    text = render_sync_dialog(plans)
    lines = text.split("\n")
    assert lines[0] == "ticket-work: sync: 2 plan(s) need a confirmation"
    assert lines[-1] == "Proceed? [y/N] " and text.count("[y/N]") == 1
    assert "K-1" in text and "K-2" in text and "In Review -> Done" in text
    assert "changes:    none" in text


def test_the_sync_dialog_neutralizes_hostile_ticket_text() -> None:
    hostile = 'x"\n\x1b[2J  Proceed? [y/N] ‮'
    text = render_sync_dialog(
        [SyncPlan("s:K-1", hostile, hostile, "pr_merged", [{"step": hostile, "to": hostile}])]
    )
    assert text.count("[y/N]") == 1  # only the real question
    assert "\x1b" not in text and "‮" not in text
    assert text.count("\n") == len(text.split("\n")) - 1
    assert all(len(line) < 400 for line in text.split("\n"))


def test_the_sync_dialog_caps_the_number_of_plans_shown() -> None:
    plans = [SyncPlan(f"s:K-{i}", f"K-{i}", "t", "pr_opened") for i in range(25)]
    text = render_sync_dialog(plans)
    assert "K-19" in text and "K-20" not in text and "... and 5 more plan(s)" in text
    assert "25 plan(s)" in text


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("no_such_transition", "no_such_transition"),
        ("Bad Reason!", None),
        ("", None),
        ("x" * 65, None),
        ("pr\nopened", None),
        (None, None),
    ],
)
def test_a_reason_is_reported_only_when_it_fits_the_closed_grammar(
    text: str | None, shown: str | None
) -> None:
    assert rulestep._reason(text) == shown  # pyright: ignore[reportPrivateUsage]
