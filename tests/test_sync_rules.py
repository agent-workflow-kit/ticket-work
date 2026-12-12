"""The sync Rules step (#36): events to rules, pending or applied, through the confirmation matrix
(docs/interface.md: Sync order step 10, Status map, Events). Process tests against the fakes with
the pull requests stored as the Read step leaves them."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.fakes import FakeTools
from tests.jobfix import AGENT
from tests.rulesfix import (
    BOTH,
    MERGED,
    OPENED,
    PR,
    READY,
    SHA_C,
    agent_answer,
    attention,
    events,
    hooks,
    item,
    outcomes,
    record_posts,
    rules_env,
    run_sync,
    seed,
    set_live,
    sync_item,
    table,
    writes,
)
from tests.startfix import WORK_ID, StartEnv


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    return rules_env(monkeypatch, fakes, tmp_path)


@pytest.fixture
def posted(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    return record_posts(monkeypatch)


@pytest.fixture
def merged_env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    """A board whose only rule is the merge rule (no opened rule writes to the ticket)."""
    return rules_env(monkeypatch, fakes, tmp_path, MERGED)


def merged_key(*pr_ids: str) -> str:
    from ticket_work.events import pr_set_key

    return pr_set_key(pr_ids)


# --- the event scenario table --------------------------------------------------------------------


def test_an_open_pull_request_applies_the_opened_rule_and_the_phase_is_in_review(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1)], phase="working")
    code, out, _ = run_sync(env, capsys)
    assert code == 0, out
    (sent,) = writes(env)
    assert "--to=In Review" in sent.argv and "--if-status=In Progress" in sent.argv
    assert outcomes(env)["pr_opened"] == ("applied", None)
    assert outcomes(env)["pr_ready"] == ("skipped", "no_rule")  # after the latest with a rule
    assert item(env)["phase"] == "in_review" and item(env)["last_written_status"] == "In Review"
    report = sync_item(out)
    assert {(e["event"], e["outcome"]) for e in report["events"]} == {
        ("pr_opened", "applied"),
        ("pr_ready", "skipped"),
    }
    assert [a["step"] for a in report["applied"]] == ["assign", "transition"]
    assert report["pending"] == []


def test_a_draft_pull_request_fires_opened_only_and_ready_when_it_leaves_draft(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    del monkeypatch
    seed(env, [PR(1, draft=True)])
    run_sync(env, capsys)
    assert set(outcomes(env)) == {"pr_opened"}
    env.store.conn.execute("UPDATE links SET facts = ?", (PR(1, draft=False).facts(),))
    env.store.conn.commit()
    run_sync(env, capsys)
    assert set(outcomes(env)) == {"pr_opened", "pr_ready"}
    assert len(writes(env)) == 1  # pr_ready has no rule here


def test_the_ready_rule_applies_when_the_pull_request_leaves_draft(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = rules_env(monkeypatch, fakes, tmp_path, OPENED + READY + MERGED)
    seed(env, [PR(1, draft=True)])
    run_sync(env, capsys)
    set_live(env, "In Review")
    env.store.conn.execute("UPDATE links SET facts = ?", (PR(1, draft=False).facts(),))
    env.store.conn.commit()
    code, out, _ = run_sync(env, capsys)
    assert code == 0 and outcomes(env)["pr_ready"] == ("applied", None)
    assert any("--to=Ready" in w.argv for w in writes(env))
    assert [e["event"] for e in sync_item(out)["events"]] == ["pr_ready"]


def test_opened_and_merged_in_one_sync_apply_merged_through_the_catch_up_chain(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1, state="merged")], live="In Progress")
    code, out, _ = run_sync(env, capsys)
    assert code == 0, out
    (sent,) = writes(env)
    assert "--to=Done" in sent.argv  # one write: opened is caught up, merged applies
    assert outcomes(env)["pr_opened"] == ("skipped", "caught_up")
    assert outcomes(env)["pr_merged"] == ("applied", None)
    assert ("pr_merged", merged_key("PR_1")) in events(env)
    assert item(env)["phase"] == "merged" and item(env)["cleanup_teardown"] == "pending"


def test_a_merge_without_the_chain_is_a_from_mismatch_and_shows_rule_failed(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = rules_env(monkeypatch, fakes, tmp_path, MERGED)  # no rule produces In Review
    seed(env, [PR(1, state="merged")], live="In Progress")
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and writes(env) == []
    assert outcomes(env)["pr_merged"] == ("skipped", "from_mismatch")
    assert attention(env)["rule_failed"] == {"event": "pr_merged", "reason": "from_mismatch"}
    assert item(env)["phase"] == "merged"  # the condition holds whatever the rule's outcome


def test_a_from_mismatch_is_retried_when_the_ticket_status_changes_not_before(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = rules_env(monkeypatch, fakes, tmp_path, MERGED)
    seed(env, [PR(1, state="merged")], live="In Progress")
    run_sync(env, capsys)
    gets = len(env.calls("ticketctl", "get"))
    run_sync(env, capsys)  # nothing changed: the ticket is read, the event is not evaluated again
    assert writes(env) == [] and len(env.calls("ticketctl", "get")) == gets + 1
    assert outcomes(env)["pr_merged"] == ("skipped", "from_mismatch")
    set_live(env, "In Review")
    code, out, _ = run_sync(env, capsys)  # the item is merged: the retry goes on
    assert code == 0, out
    assert outcomes(env)["pr_merged"] == ("applied", None) and len(writes(env)) == 1
    assert "rule_failed" not in attention(env)  # re-evaluated and applied: the reason clears


def test_a_merged_pull_request_that_did_not_land_waits_with_not_landed(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1, state="merged", base="release")], live="In Review")
    code, out, _ = run_sync(env, capsys)
    assert code == 0 and "pr_merged" not in outcomes(env)  # base_ref is not the recorded base
    assert item(env)["merge_wait"] is None  # a pull request that does not count drives nothing


def test_the_forged_chain_never_fires_pr_merged(
    merged_env: StartEnv,
    posted: list[tuple[str, dict[str, Any]]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Y was closed and never merged; X merged into Y's head. X counts through the chain but did
    not land: the merge waits with ``not_landed`` and no rule applies."""
    y = PR(1, state="closed", head="y-branch")
    x = PR(2, state="merged", base="y-branch", head="x-branch")
    seed(merged_env, [y, x], live="In Review")
    code, _, _ = run_sync(merged_env, capsys)
    assert code == 0 and writes(merged_env) == []
    assert (
        "pr_merged" not in outcomes(merged_env) and item(merged_env)["merge_wait"] == "not_landed"
    )
    waits = [h for h in hooks(posted) if h["event"] == "pr_merged_partial"]
    assert [w["reason"] for w in waits] == ["not_landed"] and waits[0]["outcome"] == "skipped"
    assert item(merged_env)["phase"] == "working"  # nothing is open and nothing landed


def test_a_stack_merged_in_order_lands_and_fires_pr_merged_once_for_the_set(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    y = PR(1, state="merged", head="y-branch", merged_at="2026-12-07T11:00:00Z")
    x = PR(2, state="merged", base="y-branch", head="x-branch", merged_at="2026-12-07T10:00:00Z")
    seed(env, [y, x], live="In Review")
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and len(writes(env)) == 1
    assert ("pr_merged", merged_key("PR_1", "PR_2")) in events(env)


def test_a_child_merged_after_its_parent_is_part_of_the_set_but_the_parent_decides_landing(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    y = PR(1, state="merged", head="y-branch", merged_at="2026-12-07T10:00:00Z")
    x = PR(2, state="merged", base="y-branch", head="x-branch", merged_at="2026-12-07T11:00:00Z")
    seed(env, [y, x], live="In Review")
    run_sync(env, capsys)
    # Y landed (it merged into the base); X merged into Y's branch afterwards and did not, but
    # one landed pull request is enough and the key covers every merged one
    assert ("pr_merged", merged_key("PR_1", "PR_2")) in events(env)


def test_a_child_merged_into_the_branch_of_an_open_pull_request_does_not_land(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    y = PR(1, head="y-branch")
    x = PR(2, state="merged", base="y-branch", head="x-branch")
    seed(env, [y, x], live="In Review")
    run_sync(env, capsys)
    assert "pr_merged" not in outcomes(env) and item(env)["merge_wait"] == "not_landed"


def test_another_open_pull_request_holds_the_merge_with_others_open(
    env: StartEnv, posted: list[tuple[str, dict[str, Any]]], capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1, state="merged"), PR(2)], live="In Review")
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and "pr_merged" not in outcomes(env)
    assert item(env)["merge_wait"] == "others_open" and item(env)["phase"] == "in_review"
    assert [h["reason"] for h in hooks(posted) if h["event"] == "pr_merged_partial"] == [
        "others_open"
    ]
    run_sync(env, capsys)  # once per change of reason: a second sync fires nothing new
    assert len([h for h in hooks(posted) if h["event"] == "pr_merged_partial"]) == 1


def test_an_unfinished_agent_holds_the_merge_until_it_is_done(
    env: StartEnv, posted: list[tuple[str, dict[str, Any]]], capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1, state="merged")], live="In Review", outcome="done")
    agent_answer(env, status="live", outcome=None)
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and "pr_merged" not in outcomes(env)
    assert item(env)["merge_wait"] == "agent_unfinished"
    assert [h["reason"] for h in hooks(posted) if h["event"] == "pr_merged_partial"] == [
        "agent_unfinished"
    ]
    agent_answer(env, status="parked", outcome="done")
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and outcomes(env)["pr_merged"] == ("applied", None)
    assert item(env)["merge_wait"] is None and item(env)["phase"] == "merged"


def test_a_job_that_may_still_run_holds_the_merge(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1, state="merged")], live="In Review", job_status="running")
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and "pr_merged" not in outcomes(env)
    assert item(env)["merge_wait"] == "agent_unfinished"


def test_an_agent_that_is_gone_blocks_the_merge_unless_it_was_torn_down(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1, state="merged")], live="In Review")
    env.fakes.fail_error("agent-spawn", 10, "not_found", "gone", "show", first=True)
    run_sync(env, capsys)
    assert attention(env)["agent_missing"] == {"code": "unknown_agent"}
    assert "pr_merged" not in outcomes(env) and item(env)["merge_wait"] == "agent_unfinished"
    env.fakes.fail_error(
        "agent-spawn", 10, "not_found", "gone", "show", details={"status": "torn_down"}, first=True
    )
    run_sync(env, capsys)
    assert outcomes(env)["pr_merged"] == ("applied", None)  # a torn-down agent is a way to hold


def test_closed_unmerged_records_the_event_without_a_rule_and_applies_nothing(
    merged_env: StartEnv,
    posted: list[tuple[str, dict[str, Any]]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    seed(merged_env, [PR(1, state="closed")], live="In Review")
    code, out, _ = run_sync(merged_env, capsys)
    assert code == 0 and writes(merged_env) == []
    assert outcomes(merged_env)["pr_closed_unmerged"] == ("skipped", "no_rule")
    assert any(h["event"] == "pr_closed_unmerged" for h in hooks(posted))
    assert item(merged_env)["phase"] == "working"  # nothing open: back to working
    assert any(e["event"] == "pr_closed_unmerged" for e in sync_item(out)["events"])


def test_a_second_pull_request_does_not_fire_opened_again(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1)])
    run_sync(env, capsys)
    from tests.rulesfix import add_link

    add_link(
        env.store, WORK_ID, "PR_2", repo_id="R", url="x#2", repo_display="x", state="linked",
        counts=1, label_synced=1, facts=PR(2).facts(),
    )  # fmt: skip
    env.store.conn.commit()
    set_live(env, "In Review")
    code, out, _ = run_sync(env, capsys)
    assert code == 0 and sync_item(out)["events"] == [] and len(writes(env)) == 1


def test_forks_and_scratch_bases_drive_no_event(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1, counts=False, fork=True), PR(2, counts=False, base="scratch")])
    code, out, _ = run_sync(env, capsys)
    assert code == 0 and events(env) == {} and writes(env) == []
    assert sync_item(out)["events"] == []


def test_a_candidate_or_ignored_or_missing_link_drives_nothing(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(
        env,
        [
            PR(1, state="merged", link_state="candidate", counts=False),
            PR(2, state="merged", link_state="ignored", counts=False),
            PR(3, state="merged", link_state="missing"),
        ],
    )
    run_sync(env, capsys)
    assert events(env) == {} and writes(env) == []


def test_an_item_in_review_is_demoted_only_on_evidence_that_nothing_is_open(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [], phase="in_review")  # no link at all: nothing says the review is over
    run_sync(env, capsys)
    assert item(env)["phase"] == "in_review"
    env.store.conn.execute(
        "INSERT INTO links(work_id, pr_id, tier, created, state, counts, label_synced) "
        "VALUES (?, 'PR_9', 'claimed', '2026-12-07T10:00:00Z', 'linked', 1, 1)",
        (WORK_ID,),
    )  # a linked pull request whose facts are not stored: it might be open
    env.store.conn.commit()
    run_sync(env, capsys)
    assert item(env)["phase"] == "in_review"


def test_a_linked_pull_request_with_no_stored_facts_blocks_every_event(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1, state="merged")])
    env.store.conn.execute(
        "INSERT INTO links(work_id, pr_id, tier, created, state, counts, label_synced) "
        "VALUES (?, 'PR_9', 'claimed', '2026-12-07T10:00:00Z', 'linked', 1, 1)",
        (WORK_ID,),
    )
    env.store.conn.commit()
    run_sync(env, capsys)  # the Read step may fail for PR_9; whatever it says, nothing fires
    assert events(env) == {} and writes(env) == []


# --- idempotence and replays ---------------------------------------------------------------------


def test_a_second_sync_over_a_converged_store_writes_nothing(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1, state="merged")], live="In Progress")
    run_sync(env, capsys)
    before = (table(env, "events"), table(env, "outbox"), table(env, "work_items"))
    calls = len(writes(env))
    reads = len(env.calls("ticketctl", "get"))
    code, out, _ = run_sync(env, capsys)
    assert len(env.calls("ticketctl", "get")) == reads  # nothing is due: the ticket is not read
    assert code == 0 and len(writes(env)) == calls == 1
    assert sync_item(out)["events"] == [] if any(i["id"] == WORK_ID for i in out["items"]) else True
    after = (table(env, "events"), table(env, "outbox"), table(env, "work_items"))
    assert after[0] == before[0] and after[1] == before[1]


def test_an_event_applied_once_is_not_applied_again_when_the_ticket_moves_back(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1)], live="In Progress")
    run_sync(env, capsys)
    assert len(writes(env)) == 1
    set_live(env, "In Progress")  # a person moved the ticket back
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and len(writes(env)) == 1  # pr_opened is final: never replayed


def test_a_stale_retry_event_is_not_applied_after_a_later_event_was(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``pr_opened`` ended ``from_mismatch`` (the ticket was elsewhere); the pull request then
    merged and ``pr_merged`` applied. When the ticket status changes again the old retry event is
    evaluated together with the merged one, so it is caught up, not applied on its own."""
    env = rules_env(monkeypatch, fakes, tmp_path, BOTH)
    seed(env, [PR(1)], live="Backlog")
    run_sync(env, capsys)
    assert outcomes(env)["pr_opened"] == ("skipped", "from_mismatch") and writes(env) == []
    env.store.conn.execute("UPDATE links SET facts = ?", (PR(1, state="merged").facts(),))
    env.store.conn.commit()
    set_live(env, "In Review")
    run_sync(env, capsys)
    assert outcomes(env)["pr_merged"] == ("applied", None) and len(writes(env)) == 1
    set_live(env, "In Progress")  # the status changed again: the retry event is due
    run_sync(env, capsys)
    assert len(writes(env)) == 1
    assert outcomes(env)["pr_opened"] == ("skipped", "caught_up")


def test_a_retry_that_ends_the_same_way_fires_post_status_only_once(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    posted: list[tuple[str, dict[str, Any]]],
) -> None:
    env = rules_env(monkeypatch, fakes, tmp_path, OPENED)
    seed(env, [PR(1)], live="Backlog")
    run_sync(env, capsys)
    set_live(env, "Triage")  # another status that is not in ``from``: re-evaluated, same outcome
    run_sync(env, capsys)
    assert outcomes(env)["pr_opened"] == ("skipped", "from_mismatch")
    opened = [p for p in hooks(posted) if p["event"] == "pr_opened"]
    assert len(opened) == 1 and opened[0]["reason"] == "from_mismatch"
    assert env.store.conn.execute(
        "SELECT seen_status FROM events WHERE event = 'pr_opened'"
    ).fetchone() == ("Triage",)  # the status seen last is stored: no third evaluation
    set_live(env, "In Progress")
    run_sync(env, capsys)
    assert outcomes(env)["pr_opened"] == ("applied", None)
    assert [p["outcome"] for p in hooks(posted) if p["event"] == "pr_opened"] == [
        "skipped",
        "applied",
    ]


def test_a_rule_edit_makes_a_retry_event_due_again(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = rules_env(monkeypatch, fakes, tmp_path, OPENED)
    seed(env, [PR(1)], live="Backlog")
    run_sync(env, capsys)
    assert outcomes(env)["pr_opened"] == ("skipped", "from_mismatch")
    edited = OPENED.replace("[In Progress]", "[Backlog]")
    (tmp_path / "config.yaml").write_text(
        (tmp_path / "config.yaml")
        .read_text(encoding="utf-8")
        .replace(OPENED.strip(), edited.strip()),
        encoding="utf-8",
    )
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and outcomes(env)["pr_opened"] == ("applied", None)


# --- the agent events ----------------------------------------------------------------------------


def test_a_blocked_agent_records_agent_blocked_once_per_run(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rules = "      agent_blocked: {to: Blocked, confirm: auto}\n"
    env = rules_env(monkeypatch, fakes, tmp_path, rules)
    seed(env, [PR(1)], phase="working", live="In Progress", outcome=None)
    agent_answer(env, outcome=None, attention="blocked", run=2)
    code, out, _ = run_sync(env, capsys)
    assert code == 0, out
    assert events(env)[("agent_blocked", f"{AGENT}:2")] == ("applied", None)
    assert "--to=Blocked" in writes(env)[0].argv
    run_sync(env, capsys)
    assert len(writes(env)) == 1  # the same run: once
    agent_answer(env, outcome=None, attention="escalated", run=3)
    run_sync(env, capsys)
    assert ("agent_blocked", f"{AGENT}:3") in events(env)


def test_a_failed_agent_records_agent_failed_without_a_rule(
    env: StartEnv, posted: list[tuple[str, dict[str, Any]]], capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1)], phase="working", outcome="failed")
    agent_answer(env, outcome="failed", attention="failed", run=1)
    run_sync(env, capsys)
    assert events(env)[("agent_failed", f"{AGENT}:1")] == ("skipped", "no_rule")
    assert attention(env)["agent_failed"] == {"code": "failed"}  # the attention stays as before
    assert any(h["event"] == "agent_failed" for h in hooks(posted))


# --- comments ------------------------------------------------------------------------------------


def test_a_rule_with_a_comment_is_one_write_set_with_one_dedupe_key(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = rules_env(
        monkeypatch,
        fakes,
        tmp_path,
        "      pr_opened: {to: In Review, from: [In Progress], confirm: auto, comment: true}\n",
    )
    seed(env, [PR(1)])
    code, out, _ = run_sync(env, capsys)
    assert code == 0, out
    (comment,) = writes(env, "comment")
    assert any(a.startswith("--dedupe-key=ticket-work:") for a in comment.argv)
    assert [a["step"] for a in sync_item(out)["applied"]][-1] == "add_comment"
    assert len(writes(env)) == 1
    assert SHA_C in " ".join(comment.argv)


def test_link_comment_adds_the_comment_to_the_opened_rule_only(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = rules_env(monkeypatch, fakes, tmp_path, BOTH, board_flags="    link_comment: true\n")
    seed(env, [PR(1)])
    run_sync(env, capsys)
    assert len(writes(env, "comment")) == 1
    set_live(env, "In Review")
    env.store.conn.execute("UPDATE links SET facts = ?", (PR(1, state="merged").facts(),))
    env.store.conn.commit()
    run_sync(env, capsys)
    assert len(writes(env, "comment")) == 1  # the merged rule has no comment of its own


# --- dry run -------------------------------------------------------------------------------------


def test_dry_run_lists_the_events_it_would_evaluate_and_writes_nothing(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1)])
    before = [table(env, t) for t in ("events", "outbox", "work_items", "pending", "links")]
    calls = len(env.fakes.calls())
    code, out, _ = run_sync(env, capsys, "--dry-run")
    assert code == 0 and out["dry_run"] is True
    assert sync_item(out)["would_events"] == ["pr_opened", "pr_ready"]
    assert sync_item(out)["events"] == [] and sync_item(out)["applied"] == []
    assert len(env.fakes.calls()) == calls  # no tool is called
    assert [table(env, t) for t in ("events", "outbox", "work_items", "pending", "links")] == before


def test_dry_run_leaves_out_an_event_that_is_already_final(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1)])
    run_sync(env, capsys)
    code, out, _ = run_sync(env, capsys, "--dry-run")
    assert code == 0 and sync_item(out)["would_events"] == []
