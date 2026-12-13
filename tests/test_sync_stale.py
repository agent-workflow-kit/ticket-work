"""The sync Stale flags step (#38, docs/interface.md: Sync order step 9, Stale and diverged work):
``pr_idle``, ``superseded``, ``pr_closed_unmerged`` and ``ticket_diverged`` from the facts the
Read step stored, and the one release of a diverged claim. Process tests against the fakes."""

from __future__ import annotations

import json
import signal
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from tests.claimfix import NOW, entry, listing
from tests.fakes import FakeTools
from tests.rulesfix import (
    MERGED,
    OPENED,
    PR,
    add_second_item,
    attention,
    events,
    hooks,
    item,
    outcomes,
    quiet,
    record_posts,
    rules_env,
    run_sync,
    seed,
    sync_child,
    sync_item,
    table,
    writes,
)
from tests.startfix import KEY, WORK_ID, StartEnv, sample

OLD = "2026-11-01T00:00:00Z"  # more than 14 days before the clock (2026-12-07T12:00:00Z)
IDLE = {"updated_at": OLD, "activity_at": OLD}
SECOND = "main:DEMO-3"


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    return rules_env(monkeypatch, fakes, tmp_path, MERGED)


@pytest.fixture
def posted(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    return record_posts(monkeypatch)


def claim_state(
    env: StartEnv,
    state: str,
    *,
    status: str | None = None,
    key: str = KEY,
    others: tuple[dict[str, Any], ...] = (),
    now: datetime | None = None,
) -> None:
    """The listing of ``claims --holder``: the item's claim in ``state`` (and the ticket's status
    as ticket-queue last saw it)."""
    clock = now if now is not None else NOW
    claim = entry(key, holder=env.holder, state=state, now=clock)
    if status is not None:
        claim["ticket"]["status"]["name"] = status
    env.fakes.respond("ticket-queue", "claims", payload=listing(claim, *others), first=True)


def releases(env: StartEnv) -> list[Any]:
    return env.calls("ticket-queue", "release")


def claim_calls(env: StartEnv) -> list[Any]:
    return env.calls("ticket-queue", "claim")


def state_dump(env: StartEnv) -> dict[str, list[dict[str, Any]]]:
    return {t: table(env, t) for t in ("work_items", "links", "events", "pending", "outbox")}


# --- pr_idle -------------------------------------------------------------------------------------


def test_an_open_pull_request_without_activity_sets_pr_idle_once_and_new_activity_clears_it(
    env: StartEnv, capsys: pytest.CaptureFixture[str], posted: list[tuple[str, dict[str, Any]]]
) -> None:
    seed(env, [PR(1, extra=IDLE)])
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and "pr_idle" in attention(env)
    run_sync(env, capsys)
    fired = [p for p in hooks(posted, "post-attention") if p["reason"] == "pr_idle"]
    assert len(fired) == 1 and fired[0]["dedupe_key"] == f"{WORK_ID}:pr_idle"
    # a push (newer activity) clears the flag at the next run
    env.store.conn.execute(
        "UPDATE links SET facts = ? WHERE pr_id = 'PR_1'",
        (PR(1, extra={"updated_at": OLD, "activity_at": "2026-12-06T00:00:00Z"}).facts(),),
    )
    env.store.conn.commit()
    run_sync(env, capsys)
    assert "pr_idle" not in attention(env)


def test_pr_idle_uses_the_configured_threshold(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    quick = rules_env(monkeypatch, fakes, tmp_path, MERGED, extra="sync:\n  pr_idle_after: 1h\n")
    seed(
        quick,
        [
            PR(
                1,
                extra={"updated_at": "2026-12-07T09:00:00Z", "activity_at": "2026-12-07T09:00:00Z"},
            )
        ],
    )
    run_sync(quick, capsys)
    assert "pr_idle" in attention(quick)


def test_a_recent_pull_request_is_not_idle(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1)])
    run_sync(env, capsys)
    assert "pr_idle" not in attention(env)


def test_pr_idle_ignores_pull_requests_that_do_not_count_and_closed_ones(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1, extra=IDLE, base="elsewhere"), PR(2, state="closed", extra=IDLE)])
    run_sync(env, capsys)
    assert "pr_idle" not in attention(env)


def test_one_active_pull_request_keeps_the_item_from_pr_idle(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1, extra=IDLE), PR(2)])
    run_sync(env, capsys)
    assert "pr_idle" not in attention(env)


# --- pr_closed_unmerged --------------------------------------------------------------------------


def test_every_counting_pull_request_closed_sets_the_flag_with_no_ticket_write(
    env: StartEnv, capsys: pytest.CaptureFixture[str], posted: list[tuple[str, dict[str, Any]]]
) -> None:
    seed(env, [PR(1, state="closed"), PR(2, state="closed")])
    code, out, _ = run_sync(env, capsys)
    assert code == 0 and "pr_closed_unmerged" in attention(env)
    assert writes(env) == [] and writes(env, "comment") == []  # no transition, no comment
    assert outcomes(env)["pr_closed_unmerged"] == ("skipped", "no_rule")
    assert item(env)["phase"] == "working"  # the evidence that nothing is open demotes the phase
    status = [p for p in hooks(posted) if p["event"] == "pr_closed_unmerged"]
    assert [(p["outcome"], p["reason"]) for p in status] == [("skipped", "no_rule")]
    assert [e["event"] for e in sync_item(out)["events"] if e["event"] == "pr_closed_unmerged"]
    assert env.calls("forgectl", "close") == [] and env.calls("wtctl", "teardown") == []


def test_the_flag_clears_when_a_counting_pull_request_is_open_again(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1, state="closed")])
    run_sync(env, capsys)
    assert "pr_closed_unmerged" in attention(env)
    # a new pull request opens (here: the stored link of the Read step)
    from tests.storefix import add_link

    add_link(
        env.store, WORK_ID, "PR_2", repo_id="R_kgDOexample7",
        url="host.example/org/repo#2", repo_display="host.example/org/repo",
        state="linked", counts=1, label_synced=1, facts=PR(2).facts(),
    )  # fmt: skip
    env.store.conn.commit()
    run_sync(env, capsys)
    assert "pr_closed_unmerged" not in attention(env)


def test_a_merged_pull_request_means_no_closed_unmerged_flag(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1, state="closed"), PR(2, state="merged")])
    run_sync(env, capsys)
    assert "pr_closed_unmerged" not in attention(env)


def test_a_closed_pull_request_that_does_not_count_does_not_set_the_flag(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1, state="closed", base="elsewhere")])
    run_sync(env, capsys)
    assert "pr_closed_unmerged" not in attention(env)


# --- superseded ----------------------------------------------------------------------------------


def test_a_newer_pull_request_on_the_same_base_supersedes_the_older_open_one(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1), PR(2)])
    run_sync(env, capsys)
    assert attention(env)["superseded"] == {"pr_ids": ["PR_1"]}


def test_a_closed_older_pull_request_is_superseded_too(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1, state="closed"), PR(2)])
    run_sync(env, capsys)
    assert attention(env)["superseded"] == {"pr_ids": ["PR_1"]}


def test_stacked_pull_requests_are_not_superseded(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1, base="main"), PR(2, base="feature/p1")])
    run_sync(env, capsys)
    assert "superseded" not in attention(env)


def test_the_older_merged_pull_request_is_never_superseded(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1, state="merged"), PR(2)])
    run_sync(env, capsys)
    assert "superseded" not in attention(env)


def test_a_pull_request_with_no_number_never_pairs(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1), PR(2)])
    env.store.conn.execute("UPDATE links SET url = 'host.example/org/repo' WHERE pr_id = 'PR_2'")
    env.store.conn.commit()
    run_sync(env, capsys)
    assert "superseded" not in attention(env)


def test_superseded_clears_when_the_pair_no_longer_exists(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1), PR(2)])
    run_sync(env, capsys)
    env.store.conn.execute(
        "UPDATE links SET facts = ? WHERE pr_id = 'PR_1'", (PR(1, state="merged").facts(),)
    )
    env.store.conn.commit()
    run_sync(env, capsys)
    assert "superseded" not in attention(env)


def test_the_event_superseded_declines_are_not_confused_with_the_flag(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    """The flag is read from the facts and does not touch the recorded events."""
    seed(env, [PR(1), PR(2)])
    run_sync(env, capsys)
    assert not any(v == ("declined", "superseded") for v in events(env).values())


# --- facts that cannot be judged, failures -------------------------------------------------------


def test_a_link_with_unreadable_facts_changes_no_flag(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1, extra=IDLE)])
    run_sync(env, capsys)
    assert "pr_idle" in attention(env)
    env.store.conn.execute("UPDATE links SET facts = NULL WHERE pr_id = 'PR_1'")
    env.store.conn.commit()
    run_sync(env, capsys)
    assert "pr_idle" in attention(env)  # not cleared: that pull request might be open


def test_unreadable_facts_do_not_set_a_flag_either(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1, state="closed")])
    env.store.conn.execute('UPDATE links SET facts = \'{"state": "weird"}\'')
    env.store.conn.commit()
    run_sync(env, capsys)
    assert not {"pr_closed_unmerged", "pr_idle", "superseded"} & set(attention(env))


def test_a_failed_read_in_the_run_sets_and_clears_no_flag(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    stale = {**IDLE, "read_at": "2026-12-07T09:00:00Z"}  # due for a re-read
    seed(env, [PR(1, extra=stale)])
    env.fakes.fail_exit("forgectl", 12, "show")
    env.fakes.fail_exit("forgectl", 12, "snapshot")
    code, out, _ = run_sync(env, capsys)
    assert code == 12 and "pr_idle" not in attention(env)
    assert {e["step"] for e in sync_item(out)["errors"]} & {"read", "discovery"}


def test_a_failed_idle_probe_never_sets_pr_idle(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    """Idle needs the probe: a failed probe keeps the stored activity and sets no flag."""
    seed(
        env,
        [PR(1, extra={"updated_at": OLD, "activity_at": OLD, "read_at": "2026-12-01T00:00:00Z"})],
    )
    env.fakes.respond(
        "forgectl", "show", payload=sample("forgectl/show/github-open"), validate=False
    )
    env.fakes.fail_exit("forgectl", 12, "snapshot")
    run_sync(env, capsys)
    assert "pr_idle" not in attention(env)


def test_the_flags_are_not_judged_for_items_outside_the_active_phases(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1, state="closed")], phase="stopped")
    run_sync(env, capsys)
    assert attention(env) == {}


def test_a_merged_item_loses_the_pull_request_flags(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1, state="merged")], live="In Review")
    env.store.conn.execute(
        "UPDATE work_items SET attention = ? WHERE id = ?",
        (
            json.dumps(
                [
                    {"reason": r, "detail": None, "since": "2026-12-01T00:00:00Z"}
                    for r in ("pr_idle", "pr_closed_unmerged")
                ]
            ),
            WORK_ID,
        ),
    )
    env.store.conn.commit()
    run_sync(env, capsys)
    assert item(env)["phase"] == "merged"
    assert not {"pr_idle", "pr_closed_unmerged", "superseded"} & set(attention(env))


def test_one_failing_item_does_not_stop_the_flags_of_the_others(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1, extra=IDLE)])
    add_second_item(env, "DEMO-3", prs=[PR(31, extra=IDLE)])
    env.store.conn.execute("UPDATE work_items SET repo = NULL WHERE id = ?", (WORK_ID,))
    env.store.conn.commit()  # a hook cannot fire for an item with no repository: its step fails
    code, out, _ = run_sync(env, capsys)
    assert code == 1  # every failure was internal (the attention could not fire its hook)
    flagged = {r["id"] for r in table(env, "work_items") if "pr_idle" in (r["attention"] or "")}
    assert SECOND in flagged and WORK_ID not in flagged
    assert any(e["step"] == "stale" and e["work_id"] == WORK_ID for e in out["errors"])


def test_sync_key_judges_only_that_item(env: StartEnv, capsys: pytest.CaptureFixture[str]) -> None:
    seed(env, [PR(1, extra=IDLE)])
    add_second_item(env, "DEMO-3", prs=[PR(31, extra=IDLE)])
    run_sync(env, capsys, "DEMO-3")
    flagged = {r["id"] for r in table(env, "work_items") if "pr_idle" in (r["attention"] or "")}
    assert flagged == {SECOND}


def test_dry_run_writes_nothing_and_calls_nothing(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1, extra=IDLE), PR(2)])
    claim_state(env, "gone")
    before = state_dump(env)
    calls = len(env.fakes.calls())
    code, out, _ = run_sync(env, capsys, "--dry-run")
    assert code == 0 and out["dry_run"] is True
    assert state_dump(env) == before and len(env.fakes.calls()) == calls


def test_a_converged_store_is_not_written_again(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1, extra=IDLE), PR(2)])
    run_sync(env, capsys)
    first = {r["id"]: (r["attention"], r["updated"]) for r in table(env, "work_items")}
    run_sync(env, capsys)
    assert {r["id"]: (r["attention"], r["updated"]) for r in table(env, "work_items")} == first


# --- ticket_diverged -----------------------------------------------------------------------------


def test_a_gone_ticket_records_the_divergence_then_releases_the_claim_once(
    env: StartEnv, capsys: pytest.CaptureFixture[str], posted: list[tuple[str, dict[str, Any]]]
) -> None:
    seed(env, [PR(1)])
    claim_state(env, "gone")
    code, out, _ = run_sync(env, capsys)
    assert code == 0 and attention(env)["ticket_diverged"] == {"code": "gone"}
    assert item(env)["cleanup_claim"] == "released" and item(env)["claim"] is None
    (rel,) = releases(env)
    assert "--holder" in rel.argv and "--failed" not in rel.argv and "--force" not in rel.argv
    assert out["claims_released"] == 1
    fired = [p for p in hooks(posted, "post-attention") if p["reason"] == "ticket_diverged"]
    assert len(fired) == 1
    # excluded from renewal and re-take from then on; the release never repeats
    claim_state(env, "gone")
    run_sync(env, capsys)
    run_sync(env, capsys)
    assert len(releases(env)) == 1 and claim_calls(env) == []
    assert "claim_lost" not in attention(env) and "ticket_diverged" in attention(env)


def test_a_diverged_item_gets_no_ticket_write_and_its_rules_are_skipped(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = rules_env(monkeypatch, fakes, tmp_path, OPENED + MERGED)
    seed(env, [PR(1)], phase="working")
    claim_state(env, "gone")
    run_sync(env, capsys)
    assert writes(env) == [] and env.calls("ticketctl", "get") == []
    assert outcomes(env)["pr_opened"] == ("skipped", "item_diverged")
    # sync keeps reading facts and raising hooks: the phase still follows the pull request
    assert item(env)["phase"] == "in_review"


@pytest.mark.parametrize(
    ("assignee", "diverged"),
    [(None, True), ("acct-0001", True), ("acct-colleague", False)],
    ids=["unassigned-at-start", "assigned-to-me-at-start", "held-by-a-colleague-at-start"],
)
def test_reassigned_judges_the_baseline_assignee(
    env: StartEnv, capsys: pytest.CaptureFixture[str], assignee: str | None, diverged: bool
) -> None:
    seed(env, [PR(1)], start_assignee=assignee)
    claim_state(env, "reassigned")
    env.fakes.respond(
        "ticketctl", "whoami", payload=sample("ticketctl/whoami/provider"), first=True
    )
    run_sync(env, capsys)
    assert ("ticket_diverged" in attention(env)) is diverged
    assert len(releases(env)) == int(diverged)


def test_a_whoami_failure_decides_nothing(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1)], start_assignee="acct-0001")
    claim_state(env, "reassigned")
    env.fakes.fail_exit("ticketctl", 12, "whoami", first=True)
    code, out, _ = run_sync(env, capsys)
    assert code == 12 and "ticket_diverged" not in attention(env) and releases(env) == []
    assert any(e["step"] == "stale" for e in out["errors"])
    assert item(env)["cleanup_claim"] == "held"


def test_a_ticket_done_by_someone_else_diverges(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1)], last_written_status="In Progress")
    claim_state(env, "done", status="Done")
    run_sync(env, capsys)
    assert attention(env)["ticket_diverged"] == {"code": "done"}
    assert len(releases(env)) == 1


def test_a_done_ticket_at_the_status_ticket_work_wrote_does_not_diverge(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1)], last_written_status="Done")
    claim_state(env, "done", status="Done")
    run_sync(env, capsys)
    assert "ticket_diverged" not in attention(env) and releases(env) == []


def test_a_done_ticket_with_a_merged_pull_request_does_not_diverge(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1), PR(2, state="merged")], last_written_status="In Progress")
    claim_state(env, "done", status="Done")
    run_sync(env, capsys)
    assert "ticket_diverged" not in attention(env) and releases(env) == []


def test_a_done_ticket_whose_status_cannot_be_compared_does_not_diverge() -> None:
    """A claim entry with no status name is no evidence (pure: the listing schema has one)."""
    from ticket_work.claims import parse_entry
    from ticket_work.stale import divergence

    raw = entry(KEY, holder="h", state="done")
    raw["ticket"] = {"title": "x"}
    parsed = parse_entry(raw)
    assert parsed is not None and parsed.ticket_status is None
    row = {"start_assignee": None, "last_written_status": "In Progress"}
    assert divergence(row, parsed, [], account=None, due=False) is None  # type: ignore[arg-type]


def test_a_done_ticket_diverges_only_after_the_due_rule_was_evaluated(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A rule of the board is still due (``pr_opened``): ticket-work moves the ticket itself, so
    a done ticket is not a divergence until the rule is settled."""
    env = rules_env(monkeypatch, fakes, tmp_path, OPENED)
    seed(env, [PR(1)], phase="working", last_written_status="In Progress")
    claim_state(env, "done", status="Done")
    run_sync(env, capsys)
    assert "ticket_diverged" not in attention(env) and releases(env) == []
    assert outcomes(env)["pr_opened"][0] in ("applied", "skipped", "pending")
    run_sync(env, capsys)  # the rule is settled now: the status differs from the one written
    assert "ticket_diverged" in attention(env) and len(releases(env)) == 1


@pytest.mark.parametrize("state", ["ok", "moved"])
def test_other_claim_states_do_not_diverge(
    env: StartEnv, capsys: pytest.CaptureFixture[str], state: str
) -> None:
    seed(env, [PR(1)])
    claim_state(env, state)
    run_sync(env, capsys)
    assert "ticket_diverged" not in attention(env) and releases(env) == []


def test_a_hidden_entry_and_a_missing_entry_diverge_nothing_here(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1)])
    env.fakes.respond(
        "ticket-queue",
        "claims",
        payload=listing({"site": "main", "key": KEY, "requested_keys": [], "hidden": True}),
        first=True,
    )
    run_sync(env, capsys)
    assert "ticket_diverged" not in attention(env)
    env.fakes.respond("ticket-queue", "claims", payload=listing(), first=True)
    env.fakes.respond("ticket-queue", "claim", sample="claim/default", first=True)
    run_sync(env, capsys)
    assert "ticket_diverged" not in attention(env)  # a lapsed claim is the Claims step's


def test_an_incomplete_or_failed_listing_judges_no_divergence(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1)])
    claim = entry(KEY, holder=env.holder, state="gone")
    env.fakes.respond("ticket-queue", "claims", payload=listing(claim, complete=False), first=True)
    code, out, _ = run_sync(env, capsys)
    assert "ticket_diverged" not in attention(env) and releases(env) == []
    env.fakes.fail_exit("ticket-queue", 12, "claims", first=True)
    run_sync(env, capsys)
    assert "ticket_diverged" not in attention(env) and releases(env) == []
    assert item(env)["cleanup_claim"] == "held" and code in (0, 12) and out["errors"] is not None


def test_a_claim_held_by_another_holder_is_never_released(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    """The listing is of this holder; the release passes the holder and ticket-queue refuses a
    claim that is not ours, which counts as released, so nothing of another holder goes."""
    seed(env, [PR(1)])
    claim_state(env, "gone")
    env.fakes.fail_error("ticket-queue", 20, "refused", reason="claimed", command="release")
    run_sync(env, capsys)
    (rel,) = releases(env)
    assert rel.argv[rel.argv.index("--holder") + 1] == env.holder and "--force" not in rel.argv
    assert item(env)["cleanup_claim"] == "released" and "claim_lost" not in attention(env)


def test_a_failed_release_leaves_the_record_and_the_next_run_finishes_it(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1)])
    claim_state(env, "gone")
    env.fakes.fail_exit("ticket-queue", 12, "release", nth=1)
    code, out, _ = run_sync(env, capsys)
    assert code == 12 and "ticket_diverged" in attention(env)
    assert item(env)["cleanup_claim"] == "held"
    assert any(e["step"] == "stale" for e in sync_item(out)["errors"])
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and item(env)["cleanup_claim"] == "released" and claim_calls(env) == []


def test_one_failing_release_does_not_stop_the_other_item(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1)])
    add_second_item(env, "DEMO-3", prs=[PR(31)])
    both = listing(
        entry(KEY, holder=env.holder, state="gone"),
        entry("DEMO-3", holder=env.holder, state="gone"),
    )
    env.fakes.respond("ticket-queue", "claims", payload=both, first=True)
    env.fakes.fail_exit("ticket-queue", 12, "release", argv_has=(KEY,))
    run_sync(env, capsys)
    rows = {r["id"]: r for r in table(env, "work_items")}
    assert rows[SECOND]["cleanup_claim"] == "released" and rows[WORK_ID]["cleanup_claim"] == "held"
    assert "ticket_diverged" in json.loads(rows[WORK_ID]["attention"])[0]["reason"]


def test_a_flag_that_cannot_be_written_does_not_keep_a_diverged_claim_from_release(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from ticket_work import sync as sync_module

    def boom(self: Any, ps: Any, item: Any, lease: Any) -> None:
        raise RuntimeError("flag write failed")

    monkeypatch.setattr(sync_module.Sync, "_pr_flags", boom)
    seed(env, [PR(1)])
    claim_state(env, "gone")
    code, out, _ = run_sync(env, capsys)
    assert code == 1 and any(e["step"] == "stale" for e in out["errors"])
    assert "ticket_diverged" in attention(env) and len(releases(env)) == 1
    assert item(env)["cleanup_claim"] == "released"


def test_a_diverged_item_is_not_resumed(env: StartEnv, capsys: pytest.CaptureFixture[str]) -> None:
    seed(env, [PR(1)])
    claim_state(env, "gone")
    run_sync(env, capsys)
    from ticket_work.cli import main

    assert main(env.args("resume", KEY)) == 20
    assert "not_active" in capsys.readouterr().err


def test_a_lapsed_claim_that_cannot_be_retaken_is_claim_lost_and_held_again_clears_it(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, [PR(1)])
    env.fakes.respond("ticket-queue", "claims", payload=listing(), first=True)
    env.fakes.fail_error(
        "ticket-queue", 20, "refused", reason="claimed", command="claim", first=True
    )
    run_sync(env, capsys)
    assert "claim_lost" in attention(env) and releases(env) == []  # not ours: nothing released
    assert "ticket_diverged" not in attention(env)
    env.fakes.reset_rules()
    claim_state(env, "ok")
    run_sync(env, capsys)
    assert "claim_lost" not in attention(env)


# --- crash windows -------------------------------------------------------------------------------


@pytest.mark.parametrize("when", ["before", "after"])
def test_a_sync_killed_around_the_divergence_release_ends_diverged_never_claim_lost(
    env: StartEnv, when: str
) -> None:
    seed(env, [PR(1, state="closed")])
    claim_state(env, "gone", now=datetime.now(UTC))
    env.fakes.crash(when, "ticket-queue", "release", first=True)
    proc = sync_child(env)
    assert proc.returncode == -signal.SIGKILL, (proc.returncode, proc.stderr[-400:])
    assert "ticket_diverged" in attention(env) and item(env)["cleanup_claim"] == "held"
    # after the crash the claim is gone from ticket-queue (after) or still listed (before)
    env.fakes.reset_rules()
    quiet(env)
    env.fakes.respond("ticket-queue", "claims", payload=listing(), first=True)
    env.fakes.respond("ticket-queue", "release", sample="release/unchanged")
    proc = sync_child(env)
    assert proc.returncode == 0, proc.stderr[-400:]
    assert item(env)["cleanup_claim"] == "released"
    assert "ticket_diverged" in attention(env) and "claim_lost" not in attention(env)
    assert claim_calls(env) == []  # never claimed again
    proc = sync_child(env)
    assert proc.returncode == 0 and item(env)["cleanup_claim"] == "released"


def test_a_sync_killed_after_the_listing_of_the_stale_step_changes_nothing(env: StartEnv) -> None:
    seed(env, [PR(1, state="closed")])
    claim_state(env, "gone", now=datetime.now(UTC))
    env.fakes.crash("after", "ticket-queue", "claims", nth=2, first=True)
    proc = sync_child(env)
    assert proc.returncode == -signal.SIGKILL
    assert "ticket_diverged" not in attention(env) and releases(env) == []
    env.fakes.reset_rules()
    quiet(env)
    claim_state(env, "gone", now=datetime.now(UTC))
    proc = sync_child(env)
    assert proc.returncode == 0 and "ticket_diverged" in attention(env)
    assert len(releases(env)) == 1
