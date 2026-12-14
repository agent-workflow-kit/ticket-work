"""The Confirmation matrix at ``sync`` (docs/interface.md: Confirmation matrix, Pending
confirmations, Events): a rule that asks becomes a pending record (one per event key), ``confirm``
and ``reject`` end it, a newer pull request event supersedes the older records, a catch-up chain
survives into ``confirm``, a human at a terminal answers one dialog for every due plan."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.confirmfix import person
from tests.fakes import FakeTools
from tests.pendfix import confirm, reject
from tests.rulesfix import (
    PR,
    add_second_item,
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
    sync_api,
    sync_item,
    table,
    writes,
)
from tests.startfix import StartEnv

ASK_OPENED = "      pr_opened: {to: In Review, from: [In Progress], confirm: ask}\n"
ASK_MERGED = "      pr_merged: {to: Done, from: [In Review], confirm: ask}\n"
NEVER_MERGED = "      pr_merged: {to: Done, from: [In Review], confirm: never}\n"


@pytest.fixture
def posted(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    return record_posts(monkeypatch)


def ask_env(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    rules: str = ASK_OPENED + ASK_MERGED,
) -> StartEnv:
    return rules_env(monkeypatch, fakes, tmp_path, rules)


def records(env: StartEnv) -> list[dict[str, Any]]:
    return [r for r in table(env, "pending") if r["action"] in ("transition", "comment")]


# --- a rule that asks ----------------------------------------------------------------------------


def test_an_ask_rule_with_no_terminal_records_one_pending_transition(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    posted: list[tuple[str, dict[str, Any]]],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path)
    seed(env, [PR(1)])
    code, out, _ = run_sync(env, capsys)
    assert code == 0, out
    (record,) = records(env)
    assert record["action"] == "transition" and record["event"] == "pr_opened"
    assert record["rule"] == "pr_opened" and record["status"] == "open"
    assert record["actor"] == "auto:cron" and record["escalated_by"] is None
    details = json.loads(record["details"])
    assert details["event_key"] == "once" and details["writes"][-1] == "transition"
    assert outcomes(env)["pr_opened"] == ("pending", None)
    assert writes(env) == []
    assert sync_item(out)["pending"] == [record["id"]]
    assert [e["outcome"] for e in sync_item(out)["events"] if e["event"] == "pr_opened"] == [
        "pending"
    ]
    names = [h for h, _ in posted]
    assert "post-pending" in names and any(
        p["outcome"] == "pending" for p in hooks(posted) if p["event"] == "pr_opened"
    )
    run_sync(env, capsys)
    assert len(records(env)) == 1  # the open record is final for its event: never duplicated


def test_confirm_applies_the_record_and_the_event_becomes_applied(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path)
    seed(env, [PR(1)])
    run_sync(env, capsys)
    (record,) = records(env)
    code, done = confirm(env, capsys, record["id"])
    assert code == 0, done
    assert outcomes(env)["pr_opened"] == ("applied", None) and len(writes(env)) == 1
    run_sync(env, capsys)
    assert len(writes(env)) == 1 and len(records(env)) == 1


def test_reject_marks_the_event_declined_and_it_is_never_evaluated_again(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path)
    seed(env, [PR(1)])
    run_sync(env, capsys)
    (record,) = records(env)
    code, _ = reject(env, capsys, record["id"])
    assert code == 0 and outcomes(env)["pr_opened"] == ("declined", None)
    run_sync(env, capsys)
    assert len(records(env)) == 1 and writes(env) == []


def test_an_expired_record_is_dropped_and_the_event_creates_a_new_one(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path)
    seed(env, [PR(1)])
    run_sync(env, capsys)
    (first,) = records(env)
    env.store.conn.execute("UPDATE pending SET expires = '2026-12-07T11:00:00Z'")
    env.store.conn.commit()
    code, out, _ = run_sync(env, capsys)
    assert code == 0, out
    by_status = {r["id"]: r["status"] for r in records(env)}
    assert by_status[first["id"]] == "expired" and sorted(by_status.values()) == ["expired", "open"]
    assert outcomes(env)["pr_opened"] == ("pending", None) and writes(env) == []


def test_a_never_rule_is_not_applied_and_is_recorded_as_never(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path, NEVER_MERGED)
    seed(env, [PR(1, state="merged")], live="In Review")
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and writes(env) == [] and records(env) == []
    assert outcomes(env)["pr_merged"] == ("skipped", "never")
    assert "rule_failed" not in attention(env)


# --- supersession and the catch-up chain ---------------------------------------------------------


def test_a_newer_event_supersedes_the_open_record_of_an_earlier_one(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path)
    seed(env, [PR(1)])
    run_sync(env, capsys)
    (opened,) = records(env)
    env.store.conn.execute("UPDATE links SET facts = ?", (PR(1, state="merged").facts(),))
    env.store.conn.commit()
    set_live(env, "In Review")
    code, out, _ = run_sync(env, capsys)
    assert code == 0, out
    by_event = {r["event"]: r for r in records(env)}
    assert by_event["pr_opened"]["id"] == opened["id"]
    assert by_event["pr_opened"]["status"] == "rejected"
    assert json.loads(by_event["pr_opened"]["details"])["superseded_by_event"] == "pr_merged"
    assert by_event["pr_merged"]["status"] == "open"
    assert outcomes(env)["pr_opened"] == ("declined", "superseded")
    assert outcomes(env)["pr_merged"] == ("pending", None)


def test_a_record_made_through_the_chain_is_confirmed_through_the_chain_in_phase_merged(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Opened and merged between two syncs with ``ask`` rules: the merged rule's ``from`` passes
    only through the opened rule. The record keeps that, and ``confirm`` (the item is ``merged``
    by then) judges the guard the same way instead of rejecting the record."""
    env = ask_env(monkeypatch, fakes, tmp_path)
    seed(env, [PR(1, state="merged")], live="In Progress")
    run_sync(env, capsys)
    assert item(env)["phase"] == "merged" and item(env)["cleanup_teardown"] == "pending"
    merged = [r for r in records(env) if r["event"] == "pr_merged"]
    assert len(merged) == 1 and merged[0]["status"] == "open"
    assert json.loads(merged[0]["details"])["from_chain"] == ["In Review", "In Progress"]
    assert outcomes(env)["pr_opened"] == ("skipped", "caught_up")
    code, done = confirm(env, capsys, merged[0]["id"])
    assert code == 0, done
    assert outcomes(env)["pr_merged"] == ("applied", None) and len(writes(env)) == 1
    assert "--if-status=In Progress" in writes(env)[0].argv


def test_an_expired_merge_record_of_a_merged_item_is_created_again(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A merged item is covered by the Rules step only for the events that still wait: the event
    of an expired ``pr_merged`` record stays reserved, so the next sync asks again."""
    env = ask_env(monkeypatch, fakes, tmp_path, ASK_MERGED)
    seed(env, [PR(1, state="merged")], live="In Review")
    run_sync(env, capsys)
    assert item(env)["phase"] == "merged"
    (first,) = records(env)
    env.store.conn.execute("UPDATE pending SET expires = '2026-12-07T11:00:00Z'")
    env.store.conn.commit()
    code, out, _ = run_sync(env, capsys)
    assert code == 0, out
    by_status = {r["id"]: r["status"] for r in records(env)}
    assert by_status[first["id"]] == "expired" and sorted(by_status.values()) == ["expired", "open"]
    assert outcomes(env)["pr_merged"] == ("pending", None)


def test_a_chain_record_is_rejected_when_the_rule_text_changed_after_it_was_made(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path)
    seed(env, [PR(1, state="merged")], live="In Progress")
    run_sync(env, capsys)
    (merged,) = [r for r in records(env) if r["event"] == "pr_merged"]
    cfg = Path(env.cfg)
    cfg.write_text(
        cfg.read_text(encoding="utf-8").replace(
            "from: [In Review], confirm: ask", "from: [Review2], confirm: ask"
        ),
        encoding="utf-8",
    )
    code, out = confirm(env, capsys, merged["id"])
    assert code == 20 and out["error"]["reason"] == "precondition_failed"  # the narrower reading
    assert writes(env) == []


# --- the one dialog of a human sync --------------------------------------------------------------


def two_items(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    env = ask_env(monkeypatch, fakes, tmp_path)
    seed(env, [PR(1)])
    add_second_item(env)
    return env


def test_a_human_at_a_terminal_answers_one_dialog_for_every_due_plan_and_a_yes_applies_all(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = two_items(monkeypatch, fakes, tmp_path)
    with person([b"y\n"]) as terminal:
        output = sync_api(env, terminal.path)
    assert output.exit_code == 0, output.data
    text = terminal.text()
    assert terminal.prompts == 1 and text.count("Proceed? [y/N]") == 1
    assert "DEMO-2" in text and "DEMO-3" in text and "2 plan(s)" in text
    assert len(writes(env)) == 2 and records(env) == []
    got = {(r["work_id"], r["event"]): r["outcome"] for r in table(env, "events")}
    assert got[("main:DEMO-2", "pr_opened")] == "applied"
    assert got[("main:DEMO-3", "pr_opened")] == "applied"


@pytest.mark.parametrize("reply", [b"n\n", b"\n", b"maybe\n", None])
def test_a_no_records_nothing_and_the_events_stay_due(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path, reply: bytes | None
) -> None:
    env = two_items(monkeypatch, fakes, tmp_path)
    with person([reply]) as terminal:
        output = sync_api(env, terminal.path, timeout=0.5)
    assert output.exit_code == 0 and terminal.prompts == 1
    assert writes(env) == [] and records(env) == []
    assert events(env) == {}  # nothing recorded
    with person([b"y\n"]) as again:
        output = sync_api(env, again.path)  # still due: asked again at the next sync
    assert again.prompts == 1 and len(writes(env)) == 2


def test_the_dialog_shows_the_changes_of_each_plan_by_name(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = two_items(monkeypatch, fakes, tmp_path)
    with person([b"n\n"]) as terminal:
        sync_api(env, terminal.path)
    assert "In Progress" in terminal.text()  # the plan's status change, from ticketctl's dry run


def test_yes_skips_the_dialog_and_applies(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = two_items(monkeypatch, fakes, tmp_path)
    with person([]) as terminal:
        output = sync_api(env, terminal.path, yes=True)
    assert output.exit_code == 0 and terminal.prompts == 0 and len(writes(env)) == 2


def test_a_human_without_a_terminal_gets_pending_records(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = two_items(monkeypatch, fakes, tmp_path)
    output = sync_api(env, None)
    assert output.exit_code == 0 and writes(env) == []
    assert len(records(env)) == 2 and {r["actor"] for r in records(env)} == {"human:t"}


def test_an_automated_actor_never_sees_a_dialog(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = two_items(monkeypatch, fakes, tmp_path)
    with person([b"y\n"]) as terminal:
        output = sync_api(env, terminal.path, actor="auto:cron")
    assert terminal.prompts == 0 and writes(env) == [] and len(records(env)) == 2
    assert output.exit_code == 0


def test_an_unattended_cron_sync_holds_no_lease_after_the_run(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    # #39: the run that `cron install` schedules (auto:cron, no terminal) leaves no lease behind.
    env = two_items(monkeypatch, fakes, tmp_path)
    output = sync_api(env, None, actor="auto:cron")
    assert output.exit_code == 0 and len(records(env)) == 2
    assert env.store.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0


def test_the_ticket_leases_of_the_items_in_the_dialog_are_released_afterwards(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = two_items(monkeypatch, fakes, tmp_path)
    with person([b"y\n"]) as terminal:
        sync_api(env, terminal.path)
    assert env.store.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0


def test_sync_key_evaluates_only_that_item(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = two_items(monkeypatch, fakes, tmp_path)
    code, out, _ = run_sync(env, capsys, "DEMO-3")
    assert code == 0, out
    assert {r["work_id"] for r in records(env)} == {"main:DEMO-3"}
    assert {r["work_id"] for r in table(env, "events")} == {"main:DEMO-3"}
    assert [i["id"] for i in out["items"]] == ["main:DEMO-3"]
