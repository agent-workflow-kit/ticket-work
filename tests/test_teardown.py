"""Teardown after a merge (docs/interface.md: Teardown, Sync order step 11): the gate on the outcome
of the ``pr_merged`` event, the one landed pull request and its merged head, the verified agent,
the plain claim release, idempotence, isolation of items and ``--dry-run``."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.claimfix import listing
from tests.fakes import FakeTools
from tests.jobfix import AGENT, BRANCH, job_object
from tests.rulesfix import PR, add_second_item, item, quiet, run_sync, set_live, table
from tests.startfix import KEY, StartEnv, sample
from tests.teardownfix import (
    SHA_MERGED,
    SHA_SQUASH,
    attention_of,
    merged_env,
    parked_agent,
    prime,
    record_merged,
    refuse,
    releases,
    state_of,
    teardowns,
    tombstone,
    torn_down_error,
)


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    return merged_env(monkeypatch, fakes, tmp_path)


# --- the happy path -------------------------------------------------------------------------


def test_teardown_passes_the_merged_head_and_releases_the_claim_plainly(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, _ = run_sync(env, capsys)
    assert code == 0
    (call,) = teardowns(env)
    assert call.argv[:2] == ("teardown", AGENT)
    assert f"--merged-head={SHA_MERGED}" in call.argv  # the spike regression: the final head
    assert call.argv[call.argv.index("--actor") + 1] == "auto:cron"
    assert "--force" not in call.argv
    (release,) = releases(env)
    assert "--force" not in release.argv and "--failed" not in release.argv
    assert release.argv[release.argv.index("--holder") + 1] == env.holder
    assert state_of(env) == ("done", "released")
    assert "teardown_refused" not in attention_of(env)


def test_the_merged_head_is_the_final_head_not_the_squash_commit(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    made = merged_env(
        monkeypatch,
        fakes,
        tmp_path,
        prs=[PR(1, state="merged", head=BRANCH, extra={"head_sha": SHA_SQUASH})],
    )
    run_sync(made, capsys)
    (call,) = teardowns(made)
    assert f"--merged-head={SHA_MERGED}" in call.argv
    assert SHA_SQUASH not in " ".join(call.argv)


def test_a_second_sync_after_the_teardown_changes_nothing(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    run_sync(env, capsys)
    settled = (table(env, "work_items"), table(env, "events"), table(env, "outbox"))
    seen = (len(teardowns(env)), len(releases(env)))
    code, out, _ = run_sync(env, capsys)
    assert code == 0
    assert (len(teardowns(env)), len(releases(env))) == seen
    assert (table(env, "work_items"), table(env, "events"), table(env, "outbox")) == settled
    assert out["claims_released"] == 0


# --- the gate: the outcome of the pr_merged event ---------------------------------------------


@pytest.mark.parametrize(
    ("outcome", "reason"),
    [
        ("applied", None),
        ("declined", None),
        ("declined", "superseded"),
        ("skipped", "caught_up"),
        ("skipped", "no_rule"),
        ("skipped", "never"),
        ("skipped", "item_diverged"),
    ],
)
def test_cleanup_runs_once_the_pr_merged_event_has_a_final_outcome(
    env: StartEnv, capsys: pytest.CaptureFixture[str], outcome: str, reason: str | None
) -> None:
    record_merged(env, outcome, reason)
    run_sync(env, capsys)
    assert len(teardowns(env)) == 1 and state_of(env) == ("done", "released")


@pytest.mark.parametrize(
    ("outcome", "reason"),
    [
        ("pending", None),
        ("failed", "rejected"),
        ("skipped", "from_mismatch"),
        ("skipped", "vetoed"),
        ("reserved", None),
    ],
)
def test_cleanup_waits_while_the_pr_merged_rule_is_outstanding(
    env: StartEnv, capsys: pytest.CaptureFixture[str], outcome: str, reason: str | None
) -> None:
    # the ticket is not In Review: the Rules step, which runs first, can only skip the retry
    # with ``from_mismatch`` (outstanding too)
    set_live(env, "To Do")
    record_merged(env, None if outcome == "reserved" else outcome, reason)
    run_sync(env, capsys)
    assert teardowns(env) == [] and releases(env) == []
    assert state_of(env) == ("pending", "held")  # the claim is kept and renewed meanwhile


def test_cleanup_waits_when_the_item_has_no_pr_merged_event_at_all(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    made = merged_env(monkeypatch, fakes, tmp_path, outcome=None)
    run_sync(made, capsys)
    assert teardowns(made) == [] and releases(made) == []


def test_every_pr_merged_row_must_be_settled(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    set_live(env, "To Do")
    env.store.conn.execute(
        "INSERT INTO events(work_id, event, event_key, outcome, reason, ts) "
        "VALUES ('main:DEMO-2', 'pr_merged', 'other', 'failed', 'rejected', '2026-12-07T11:59:30Z')"
    )
    env.store.conn.commit()
    run_sync(env, capsys)
    assert teardowns(env) == []


def test_the_cleanup_state_alone_never_starts_a_teardown(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    record_merged(env, "pending")
    env.store.conn.execute("UPDATE work_items SET cleanup_teardown = 'refused'")
    env.store.conn.commit()
    run_sync(env, capsys)
    assert teardowns(env) == []


# --- which pull request ----------------------------------------------------------------------


def test_no_landed_pull_request_of_the_repository_and_branch_refuses_without_a_call(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    made = merged_env(monkeypatch, fakes, tmp_path, prs=[PR(1, state="merged", head="other")])
    run_sync(made, capsys)
    assert teardowns(made) == [] and releases(made) == []
    assert state_of(made) == ("pending", "held")  # stays pending (Teardown)
    assert attention_of(made)["teardown_refused"] == {"code": "no_matching_pr"}


@pytest.mark.parametrize(
    "pr",
    [
        PR(1, state="merged", head=BRANCH, base="elsewhere", counts=False),  # did not land
        PR(1, state="merged", head=BRANCH, link_state="ignored"),
        PR(1, state="merged", head=BRANCH, link_state="candidate"),
        PR(1, state="merged", head=BRANCH, link_state="missing"),
        PR(1, state="closed", head=BRANCH),
        PR(1, state="merged", head=BRANCH, extra={"merged_head_sha": None}),
        PR(1, state="merged", head=BRANCH, extra={"merged_head_sha": "abc"}),
    ],
)
def test_only_a_linked_landed_merged_pull_request_with_a_usable_head_is_used(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    pr: PR,
) -> None:
    made = merged_env(monkeypatch, fakes, tmp_path, prs=[pr])
    run_sync(made, capsys)
    assert teardowns(made) == []
    assert attention_of(made).get("teardown_refused") == {"code": "no_matching_pr"}


def test_a_pull_request_of_another_repository_is_not_used(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    made = merged_env(monkeypatch, fakes, tmp_path)
    made.store.conn.execute("UPDATE links SET repo_display = 'host.example/org/other'")
    made.store.conn.commit()
    run_sync(made, capsys)
    assert teardowns(made) == []
    assert attention_of(made)["teardown_refused"] == {"code": "no_matching_pr"}


def test_two_merged_pull_requests_with_different_heads_are_ambiguous(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    prs = [PR(1, state="merged", head=BRANCH), PR(2, state="merged", head=BRANCH)]
    made = merged_env(monkeypatch, fakes, tmp_path, prs=prs)
    run_sync(made, capsys)
    assert teardowns(made) == []
    assert attention_of(made)["teardown_refused"] == {"code": "ambiguous_pr"}
    assert state_of(made) == ("pending", "held")  # nothing was asked of agent-spawn


def test_a_stacked_pull_request_of_another_branch_does_not_change_the_head(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    prs = [
        PR(1, state="merged", head=BRANCH),
        PR(2, state="merged", head="feature/p2", base=BRANCH),
    ]
    made = merged_env(monkeypatch, fakes, tmp_path, prs=prs)
    run_sync(made, capsys)
    (call,) = teardowns(made)
    assert f"--merged-head={SHA_MERGED}" in call.argv


# --- configuration -----------------------------------------------------------------------------


def test_teardown_false_in_config_skips_the_teardown_and_releases_the_claim(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    made = merged_env(monkeypatch, fakes, tmp_path, extra="cleanup:\n  teardown: false\n")
    made.store.conn.execute("UPDATE work_items SET cleanup_teardown = 'not_needed'")
    made.store.conn.commit()
    run_sync(made, capsys)
    assert teardowns(made) == []
    assert len(releases(made)) == 1
    assert state_of(made) == ("not_needed", "released")


def test_a_pending_teardown_that_config_no_longer_wants_becomes_not_needed(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    made = merged_env(monkeypatch, fakes, tmp_path, extra="cleanup:\n  teardown: false\n")
    run_sync(made, capsys)
    assert teardowns(made) == [] and state_of(made) == ("not_needed", "released")


# --- the claim ---------------------------------------------------------------------------------


def test_a_failed_release_keeps_the_claim_and_the_next_sync_finishes(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fakes.fail_exit("ticket-queue", 12, "release", first=True)
    code, out, _ = run_sync(env, capsys)
    assert code == 12 and any(e["step"] == "cleanup" for e in out["errors"])
    assert state_of(env) == ("done", "held")  # the teardown is not repeated, the claim stays
    env.fakes.reset_rules()

    quiet(env, live="Done")
    prime(env)
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and state_of(env) == ("done", "released")
    assert len(teardowns(env)) == 1


def test_a_claim_that_is_not_ours_is_never_forced(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fakes.fail_error(
        "ticket-queue", 20, "refused", command="release", reason="not_held", first=True
    )
    code, _, _ = run_sync(env, capsys)
    assert code == 0
    assert all("--force" not in c.argv for c in releases(env))
    assert state_of(env) == ("done", "released")  # nothing of ours is left to release


def test_a_lapsed_claim_of_a_merged_item_does_not_stop_the_teardown(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:

    env.fakes.respond("ticket-queue", "claims", payload=listing(), first=True)
    env.fakes.fail_error(
        "ticket-queue", 20, "refused", command="claim", reason="claimed", first=True
    )
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and len(teardowns(env)) == 1 and releases(env) == []
    assert state_of(env) == ("done", "released")
    assert "claim_lost" not in attention_of(env)


def test_an_item_whose_claim_is_released_still_gets_its_teardown(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.store.conn.execute("UPDATE work_items SET cleanup_claim = 'released', claim = NULL")
    env.store.conn.commit()
    run_sync(env, capsys)
    assert len(teardowns(env)) == 1 and releases(env) == []
    assert state_of(env) == ("done", "released")


# --- the agent ---------------------------------------------------------------------------------


def test_the_teardown_acts_on_the_stored_agent_id_only(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    other = parked_agent(agent_id="ag-zzzzzzzz")  # a lookalike answer for another id
    env.fakes.respond("agent-spawn", "show", payload=other, first=True)
    run_sync(env, capsys)
    assert teardowns(env) == []
    assert attention_of(env)["teardown_refused"] == {"code": "agent_unknown"}


@pytest.mark.parametrize(
    "change",
    [
        {"labels": ["ticket=DEMO-22", "owner=ticket-work"]},
        {"labels": ["ticket=DEMO-2", "owner=ticket-work-x"]},
        {"labels": ["ticket=DEMO-2"]},
        {"labels": ["ticket=DEMO-2 ", "owner=ticket-work"]},
        {"kind": "review"},
        {"repo": "host.example/org/other"},
        {"repo": None},
    ],
)
def test_an_agent_that_is_not_verifiably_ours_is_never_torn_down(
    env: StartEnv, capsys: pytest.CaptureFixture[str], change: dict[str, Any]
) -> None:
    env.fakes.respond(
        "agent-spawn", "show", payload=parked_agent(**change), first=True, validate=False
    )
    run_sync(env, capsys)
    assert teardowns(env) == [] and releases(env) == []
    assert attention_of(env)["teardown_refused"] == {"code": "agent_mismatch"}
    assert state_of(env) == ("refused", "held")


def test_a_worktree_on_another_branch_is_never_torn_down(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:

    env.fakes.respond(
        "wtctl", "show", payload={**sample("wtctl/show/default"), "branch": "other"}, first=True
    )
    run_sync(env, capsys)
    assert teardowns(env) == []
    assert attention_of(env)["teardown_refused"] == {"code": "agent_mismatch"}


def test_an_unreadable_worktree_record_refuses_as_unknown(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fakes.fail_exit("wtctl", 12, "show", first=True)
    run_sync(env, capsys)
    assert teardowns(env) == []
    assert attention_of(env)["teardown_refused"] == {"code": "agent_unknown"}


def test_a_live_agent_blocks_the_teardown(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fakes.respond(
        "agent-spawn",
        "show",
        payload=parked_agent(status="live", park_reason=None),
        first=True,
        validate=False,
    )
    run_sync(env, capsys)
    assert teardowns(env) == [] and releases(env) == []
    assert attention_of(env)["teardown_refused"] == {"code": "live"}


@pytest.mark.parametrize("status", ["queued", "starting", "running", "held", "future_status"])
def test_a_job_that_may_still_run_blocks_the_teardown(
    env: StartEnv, capsys: pytest.CaptureFixture[str], status: str
) -> None:

    env.fakes.respond(
        "jobsctl",
        "show",
        payload=job_object("running" if status == "future_status" else status)
        | ({"status": status} if status == "future_status" else {}),
        first=True,
        validate=False,
    )
    env.store.conn.execute("UPDATE work_items SET job = json_set(job, '$.status', ?)", (status,))
    env.store.conn.commit()
    run_sync(env, capsys)
    assert teardowns(env) == [] and releases(env) == []
    assert attention_of(env)["teardown_refused"] == {"code": "job_live"}


def test_an_unreadable_job_refuses_as_unknown(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fakes.fail_exit("jobsctl", 12, "show", first=True)
    run_sync(env, capsys)
    assert teardowns(env) == []


def test_no_stored_agent_and_no_candidate_has_nothing_to_tear_down(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    made = merged_env(monkeypatch, fakes, tmp_path, agent=False)
    made.fakes.respond("agent-spawn", "list", payload={"agents": []})
    run_sync(made, capsys)
    assert teardowns(made) == []
    assert state_of(made) == ("done", "released")


def test_no_stored_agent_and_a_label_match_is_never_acted_on(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    made = merged_env(monkeypatch, fakes, tmp_path, agent=False)
    made.fakes.respond("agent-spawn", "list", payload={"agents": [parked_agent()["agent"]]})
    run_sync(made, capsys)
    assert teardowns(made) == [] and releases(made) == []
    assert state_of(made)[0] == "refused"


def test_a_torn_down_agent_counts_as_done_from_show(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:

    tombstone(env)
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and teardowns(env) == []
    assert state_of(env) == ("done", "released")
    assert "teardown_refused" not in attention_of(env)


def test_a_torn_down_agent_counts_as_done_after_an_earlier_refusal(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:

    refuse(env, "dirty")
    run_sync(env, capsys)
    assert state_of(env) == ("refused", "held")
    env.fakes.reset_rules()

    quiet(env, live="Done")
    prime(env)
    tombstone(env)  # a human ran `agent-spawn teardown` by hand
    run_sync(env, capsys)
    assert state_of(env) == ("done", "released")
    assert "teardown_refused" not in attention_of(env)


def test_exit_10_torn_down_from_show_counts_as_done(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:

    torn_down_error(env, "show")
    run_sync(env, capsys)
    assert teardowns(env) == [] and state_of(env) == ("done", "released")


def test_exit_10_torn_down_from_the_teardown_call_counts_as_done(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:

    torn_down_error(env, "teardown")
    run_sync(env, capsys)
    assert len(teardowns(env)) == 1 and state_of(env) == ("done", "released")


def test_an_unknown_agent_is_refused_never_assumed_gone(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fakes.fail_error("agent-spawn", 10, "not_found", command="show", first=True)
    run_sync(env, capsys)
    assert teardowns(env) == [] and releases(env) == []
    assert attention_of(env)["teardown_refused"] == {"code": "agent_unknown"}


# --- a tombstone is done before the job and the pull request are judged -------------------------


def test_a_tombstone_is_done_although_no_pull_request_matches(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    made = merged_env(monkeypatch, fakes, tmp_path, prs=[PR(1, state="merged", head="other")])
    tombstone(made)
    run_sync(made, capsys)
    assert teardowns(made) == [] and state_of(made) == ("done", "released")
    assert "teardown_refused" not in attention_of(made)


def test_a_tombstone_after_no_matching_pr_clears_the_refusal(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    made = merged_env(monkeypatch, fakes, tmp_path, prs=[PR(1, state="merged", head="other")])
    run_sync(made, capsys)
    assert attention_of(made)["teardown_refused"] == {"code": "no_matching_pr"}
    made.fakes.reset_rules()
    quiet(made, live="Done")
    prime(made)
    tombstone(made)  # torn down by hand
    run_sync(made, capsys)
    assert state_of(made) == ("done", "released")
    assert "teardown_refused" not in attention_of(made)


def test_a_tombstone_is_done_although_the_pull_requests_are_ambiguous(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    prs = [PR(1, state="merged", head=BRANCH), PR(2, state="merged", head=BRANCH)]
    made = merged_env(monkeypatch, fakes, tmp_path, prs=prs)
    tombstone(made)
    run_sync(made, capsys)
    assert teardowns(made) == [] and state_of(made) == ("done", "released")


def test_a_tombstone_is_done_although_the_job_may_still_run(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fakes.respond("jobsctl", "show", payload=job_object("running"), first=True, validate=False)
    env.store.conn.execute("UPDATE work_items SET job = json_set(job, '$.status', 'running')")
    env.store.conn.commit()
    tombstone(env)
    run_sync(env, capsys)
    assert teardowns(env) == [] and state_of(env) == ("done", "released")


def test_a_tombstone_is_done_although_the_job_cannot_be_read(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fakes.fail_exit("jobsctl", 12, "show", first=True)
    tombstone(env)
    run_sync(env, capsys)
    assert teardowns(env) == [] and state_of(env) == ("done", "released")


def test_a_live_agent_with_no_matching_pull_request_still_refuses_without_a_call(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    made = merged_env(monkeypatch, fakes, tmp_path, prs=[PR(1, state="merged", head="other")])
    run_sync(made, capsys)
    assert teardowns(made) == [] and releases(made) == []
    assert state_of(made) == ("pending", "held")
    assert attention_of(made)["teardown_refused"] == {"code": "no_matching_pr"}


# --- the interrupted teardown (tearing_down) -------------------------------------------------


def tearing_down_error(env: StartEnv) -> None:
    env.fakes.fail_error(
        "agent-spawn",
        10,
        "not_found",
        command="show",
        details={"status": "tearing_down", "cause": None, "retryable": False, "hint": "x"},
        first=True,
    )


def test_exit_10_tearing_down_from_show_continues_with_the_stored_id(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    tearing_down_error(env)
    run_sync(env, capsys)
    (call,) = teardowns(env)
    assert call.argv[:2] == ("teardown", AGENT)
    assert state_of(env) == ("done", "released")


def test_a_printed_tearing_down_agent_is_label_checked(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fakes.respond(
        "agent-spawn",
        "show",
        payload=parked_agent(status="tearing_down", labels=["ticket=DEMO-9", "owner=ticket-work"]),
        first=True,
        validate=False,
    )
    run_sync(env, capsys)
    assert teardowns(env) == [] and releases(env) == []
    assert attention_of(env)["teardown_refused"] == {"code": "agent_mismatch"}


def test_a_printed_tearing_down_agent_on_another_branch_is_refused(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fakes.respond(
        "agent-spawn",
        "show",
        payload=parked_agent(status="tearing_down"),
        first=True,
        validate=False,
    )
    env.fakes.respond(
        "wtctl", "show", payload={**sample("wtctl/show/default"), "branch": "other"}, first=True
    )
    run_sync(env, capsys)
    assert teardowns(env) == []
    assert attention_of(env)["teardown_refused"] == {"code": "agent_mismatch"}


def test_a_printed_tearing_down_agent_that_is_ours_continues(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fakes.respond(
        "agent-spawn",
        "show",
        payload=parked_agent(status="tearing_down"),
        first=True,
        validate=False,
    )
    run_sync(env, capsys)
    assert len(teardowns(env)) == 1 and state_of(env) == ("done", "released")


def test_no_stored_id_never_reaches_a_teardown_call_on_the_continue_path(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    made = merged_env(monkeypatch, fakes, tmp_path, agent=False)
    made.fakes.respond("agent-spawn", "list", payload={"agents": [parked_agent()["agent"]]})
    tearing_down_error(made)
    run_sync(made, capsys)
    assert teardowns(made) == []


def test_an_agent_repo_in_another_case_is_refused_as_a_mismatch(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fakes.respond(
        "agent-spawn",
        "show",
        payload=parked_agent(repo=str(item(env)["repo"]).upper()),
        first=True,
        validate=False,
    )
    run_sync(env, capsys)
    assert teardowns(env) == []
    assert attention_of(env)["teardown_refused"] == {"code": "agent_mismatch"}


# --- the job that is judged (mutation survivors) ----------------------------------------------


def test_a_job_with_foreign_labels_does_not_count_as_ended(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fakes.respond(
        "jobsctl",
        "show",
        payload=job_object("done", labels=["ticket=DEMO-2"]),
        first=True,
        validate=False,
    )
    run_sync(env, capsys)
    assert teardowns(env) == [] and releases(env) == []
    assert attention_of(env)["teardown_refused"] == {"code": "job_unknown"}


def test_a_live_foreground_process_without_a_recorded_start_is_not_ended(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    import json
    import os

    job = {"id": None, "foreground": True, "pid": os.getpid()}
    env.store.conn.execute("UPDATE work_items SET job = ?", (json.dumps(job),))
    env.store.conn.commit()
    run_sync(env, capsys)
    assert teardowns(env) == []
    assert attention_of(env)["teardown_refused"] == {"code": "job_live"}


# --- isolation, dry run, one item ---------------------------------------------------------------


def test_dry_run_calls_nothing_and_writes_nothing(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    before = (table(env, "work_items"), table(env, "events"), table(env, "outbox"))
    calls = len(env.fakes.calls())
    code, out, _ = run_sync(env, capsys, "--dry-run")
    assert code == 0 and out["dry_run"] is True
    assert len(env.fakes.calls()) == calls
    assert (table(env, "work_items"), table(env, "events"), table(env, "outbox")) == before


def test_sync_of_one_key_cleans_up_that_item(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, _ = run_sync(env, capsys, KEY)
    assert code == 0 and state_of(env) == ("done", "released")
    assert len(teardowns(env)) == 1


def test_one_failing_item_does_not_block_another(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:

    second = add_second_item(
        env, "DEMO-3", prs=[PR(31, state="merged", head=BRANCH.replace("demo-2", "demo-3"))]
    )
    env.store.conn.execute(
        "UPDATE work_items SET phase = 'merged', cleanup_teardown = 'pending', agent = ?, "
        "job = NULL WHERE id = ?",
        ('{"id":"ag-bbbbbbbb","status":"parked","needs_attention":null}', second),
    )
    env.store.conn.execute(
        "INSERT INTO events(work_id, event, event_key, outcome, ts) "
        "VALUES (?, 'pr_merged', 'k3', 'applied', '2026-12-07T11:59:00Z')",
        (second,),
    )
    env.store.conn.commit()

    doc2 = parked_agent(
        agent_id="ag-bbbbbbbb",
        labels=["ticket=DEMO-3", "owner=ticket-work"],
        worktree={"record_id": "wt-bbbbbbbb", "path": "/work/wt2", "owned": True},
    )
    env.fakes.respond("agent-spawn", "show", payload=doc2, argv_has=("ag-bbbbbbbb",), first=True)
    env.fakes.respond(
        "wtctl",
        "show",
        payload={**sample("wtctl/show/default"), "branch": BRANCH.replace("demo-2", "demo-3")},
        argv_has=("wt-bbbbbbbb",),
        first=True,
    )
    done2 = sample("agent-spawn/teardown/default")
    done2["agent"]["agent_id"] = "ag-bbbbbbbb"
    env.fakes.respond(
        "agent-spawn", "teardown", payload=done2, argv_has=("ag-bbbbbbbb",), first=True
    )
    # the first item's teardown fails transiently; the second one is torn down
    env.fakes.fail_error(
        "agent-spawn", 12, "failed", command="teardown", argv_has=(AGENT,), first=True
    )
    code, out, _ = run_sync(env, capsys)
    assert code == 12
    assert any(e["work_id"] == "main:DEMO-2" and e["step"] == "cleanup" for e in out["errors"])
    first_state = item(env)["cleanup_teardown"]
    assert first_state == "pending"  # a transient failure leaves the state: retried at the next run
    ids = [c.argv[1] for c in teardowns(env)]
    assert AGENT in ids and "ag-bbbbbbbb" in ids
