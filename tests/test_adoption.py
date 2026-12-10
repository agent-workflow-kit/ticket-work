"""Agent adoption and the agent state of the restore flow (docs/interface.md, Agent adoption): table
tests of ``adopt`` (the filters of a candidate) and of ``agent_state`` (``never_ran`` only on proof,
otherwise ``ran`` or ``unknown``)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.fakes import FakeTools
from tests.jobfix import (
    AGENT,
    BRANCH,
    REPO,
    STARTED_AT,
    add_job_item,
    agent_object,
    agent_result,
    make_job_env,
    prime_job,
    run_entry,
    show_doc,
)
from tests.startfix import WORK_ID, StartEnv, sample
from ticket_work import workstore
from ticket_work.adoption import Adoption, adopt, agent_state
from ticket_work.config import load_config
from ticket_work.gateway import Gateway


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    env = make_job_env(monkeypatch, fakes, tmp_path)
    add_job_item(env)
    prime_job(env)
    return env


def gateway(env: StartEnv) -> Gateway:
    return Gateway.from_config(load_config(env.cfg).data)


def item(env: StartEnv) -> Any:
    found = workstore.load_item(env.store.conn, WORK_ID)
    assert found is not None
    return found


def candidates(env: StartEnv, *agents: dict[str, Any], branch: str = BRANCH) -> None:
    env.fakes.respond(
        "agent-spawn", "list", payload={"agents": list(agents)}, first=True, validate=False
    )
    env.fakes.respond("wtctl", "show", payload={**sample("wtctl/show/default"), "branch": branch})


def found(env: StartEnv) -> Adoption:
    return adopt(gateway(env), item(env))


# --- adopt ---------------------------------------------------------------------------------------


def test_a_candidate_that_fits_every_filter_is_adopted(env: StartEnv) -> None:
    candidates(env, agent_object())
    assert found(env) == Adoption("adopted", AGENT)


def test_a_candidate_created_exactly_at_the_run_start_is_accepted(env: StartEnv) -> None:
    candidates(env, agent_object(created=STARTED_AT))
    assert found(env) == Adoption("adopted", AGENT)


@pytest.mark.parametrize(
    "over",
    [
        {"created": "2026-12-07T11:59:59Z"},  # before run_started_at
        {"repo": "host.example/org/other"},
        {"kind": "review"},
        {"created": None},
        {"agent_id": "not-an-agent-id"},
        {"worktree": None},
        {"worktree": {"record_id": "bad", "path": "/w", "owned": True}},
    ],
)
def test_a_candidate_that_misses_a_filter_is_not_adopted(
    env: StartEnv, over: dict[str, Any]
) -> None:
    candidates(env, agent_object(**over))
    assert found(env) == Adoption("none")


@pytest.mark.parametrize(
    "labels",
    [
        ["ticket=DEMO-22", "owner=ticket-work"],  # a key that merely starts with ours
        ["ticket=DEMO-2", "owner=ticket-work-evil"],  # an owner that merely starts with ours
        ["ticket=DEMO-2"],  # no owner label
        ["owner=ticket-work"],  # no ticket label
        ["Ticket=DEMO-2", "owner=ticket-work"],  # another spelling of the name
        ["ticket=DEMO-2 ", "owner=ticket-work"],  # trailing blank
        ["ticket=demo-2", "owner=ticket-work"],  # another case
        [],
        None,
        "ticket=DEMO-2,owner=ticket-work",  # a string is not a label list
        {"ticket": "DEMO-2", "owner": "ticket-work"},  # nor is a mapping
    ],
)
def test_a_lookalike_label_is_not_adopted(env: StartEnv, labels: Any) -> None:
    """Spoofing: a candidate that the lookup returned but whose own labels are not exactly ours
    (another store's agent, another ticket's) is never adopted, whatever else fits."""
    candidates(env, agent_object(labels=labels))
    assert found(env) == Adoption("none")


def test_a_lookalike_does_not_hide_or_double_the_real_candidate(env: StartEnv) -> None:
    fake = agent_object(agent_id="ag-bcdefghi", labels=["ticket=DEMO-2", "owner=other"])
    candidates(env, fake, agent_object())
    assert found(env) == Adoption("adopted", AGENT)


def test_a_lookalike_alone_is_none_so_it_licenses_a_restore_only_with_a_clean_read(
    env: StartEnv,
) -> None:
    candidates(env, agent_object(labels=["ticket=DEMO-2"]))
    assert found(env).result == "none"  # every query and wtctl read succeeded: none, not unknown


def test_a_candidate_on_another_branch_is_not_adopted(env: StartEnv) -> None:
    candidates(env, agent_object(), branch="feat/other")
    assert found(env) == Adoption("none")


def test_the_repository_of_the_item_is_what_the_candidate_must_equal(env: StartEnv) -> None:
    with env.store.transaction() as conn:
        workstore.update_item(conn, WORK_ID, repo="host.example/org/other")
    candidates(env, agent_object())  # the agent is in REPO, the item is not
    assert REPO != "host.example/org/other" and found(env) == Adoption("none")


def test_two_accepted_candidates_are_ambiguous_and_unknown(env: StartEnv) -> None:
    candidates(env, agent_object(), agent_object(agent_id="ag-bcdefghi"))
    assert found(env) == Adoption("unknown", ambiguous=True)


def test_an_unreadable_worktree_record_is_unknown_not_none(env: StartEnv) -> None:
    env.fakes.respond("agent-spawn", "list", payload={"agents": [agent_object()]}, first=True)
    env.fakes.fail_exit("wtctl", 12, "show")
    assert found(env) == Adoption("unknown")


def test_a_failed_list_is_unknown(env: StartEnv) -> None:
    env.fakes.fail_exit("agent-spawn", 12, "list", first=True)
    assert found(env) == Adoption("unknown")


def test_an_item_without_a_run_start_is_unknown(env: StartEnv) -> None:
    with env.store.transaction() as conn:
        workstore.update_item(conn, WORK_ID, run_started_at=None)
    assert found(env) == Adoption("unknown")


# --- agent_state ---------------------------------------------------------------------------------


def state(env: StartEnv, agent_id: str | None = AGENT) -> str:
    return agent_state(gateway(env), item(env), agent_id)


def launch_phase() -> dict[str, Any]:
    return {**agent_result()["run"], "phase": "launch"}


def session_phase() -> dict[str, Any]:
    return {**agent_result()["run"], "phase": "session"}


@pytest.mark.parametrize(
    ("doc", "expected"),
    [
        (show_doc(), "never_ran"),
        (show_doc(runs=[run_entry(launch_phase())]), "never_ran"),
        (show_doc(park_reason="vetoed", runs=[run_entry(launch_phase())]), "never_ran"),
        (show_doc(park_reason="escalated", runs=[]), "never_ran"),
        # a run that has not ended (null outcome) proves nothing
        (show_doc(runs=[run_entry(None)]), "unknown"),
        (show_doc(runs=[run_entry(launch_phase()), run_entry(None)]), "unknown"),
        # no ``runs`` list at all
        (show_doc(runs=None), "unknown"),
        # an agent that is launching or live is running (or about to): never "never ran"
        (show_doc(status="launching", park_reason=None), "unknown"),
        (show_doc(status="live", park_reason=None), "unknown"),
        (show_doc(status="tearing_down"), "unknown"),
        # a session was allocated
        (show_doc(csession_id="cs-abcdefgh"), "unknown"),
        # the agent parked for a reason that is not a launch failure
        (show_doc(park_reason="done"), "unknown"),
        (show_doc(park_reason=None), "unknown"),
        # a run that left the launch phase
        (show_doc(runs=[run_entry(session_phase())]), "ran"),
        (show_doc(runs=[run_entry(launch_phase()), run_entry(session_phase())]), "ran"),
        (show_doc(status="live", park_reason=None, runs=[run_entry(session_phase())]), "ran"),
    ],
)
def test_agent_state_table(env: StartEnv, doc: dict[str, Any], expected: str) -> None:
    env.fakes.respond("agent-spawn", "show", payload=doc, validate=False)
    assert state(env) == expected


def test_agent_state_is_unknown_when_show_fails(env: StartEnv) -> None:
    env.fakes.fail_exit("agent-spawn", 12, "show")
    assert state(env) == "unknown"


def test_agent_state_is_unknown_when_the_agent_is_gone(env: StartEnv) -> None:
    env.fakes.fail_error("agent-spawn", 10, "not_found", command="show")
    assert state(env) == "unknown"


def test_no_stored_id_and_no_adopted_agent_is_never_ran(env: StartEnv) -> None:
    assert state(env, None) == "never_ran"


def test_no_stored_id_and_an_unreadable_adoption_is_unknown(env: StartEnv) -> None:
    env.fakes.fail_exit("agent-spawn", 12, "list", first=True)
    assert state(env, None) == "unknown"


def test_no_stored_id_adopts_then_reads_the_adopted_agent(env: StartEnv) -> None:
    candidates(env, agent_object())
    env.fakes.respond("agent-spawn", "show", payload=show_doc(runs=[run_entry(session_phase())]))
    assert state(env, None) == "ran"
