"""Failures and hostile input at the sync Rules step (docs/interface.md: Apply outcomes, column
"Status-map rule"; Events; Attention reasons): a failing item never blocks the others, a transient
failure is planned again at the next sync, a permanent one is recorded and shown as ``rule_failed``,
a diverged item is never written, and nothing a forge or a ticket says reaches the command line
as anything but the value of one option."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.fakes import FakeTools
from tests.rulesfix import (
    BOTH,
    PR,
    add_second_item,
    attention,
    hooks,
    item,
    outcomes,
    quiet,
    record_posts,
    rules_env,
    run_sync,
    seed,
    set_live,
    sync_item,
    table,
    writes,
)
from tests.startfix import KEY, StartEnv, ticket_doc

MERGED_AUTO = "      pr_merged: {to: Done, from: [In Review], confirm: auto}\n"


@pytest.fixture
def posted(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    return record_posts(monkeypatch)


def fail_writes(env: StartEnv, reason: str, exit_code: int = 20, **kw: Any) -> None:
    env.fakes.fail_error(
        "ticketctl",
        exit_code,
        "refused",
        command="transition",
        argv_has=("--yes",),
        reason=reason,
        validate=False,
        first=True,
        **kw,
    )


# --- transient failures --------------------------------------------------------------------------


def test_a_failed_ticket_read_leaves_the_events_due_and_the_other_item_goes_on(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = rules_env(monkeypatch, fakes, tmp_path, BOTH)
    seed(env, [PR(1)])
    add_second_item(env)
    fakes.fail_error(
        "ticketctl", 12, "rate_limited", "slow down", "get", argv_has=(KEY,), first=True
    )
    code, out, _ = run_sync(env, capsys)
    assert code == 12 and out["partial"] is True
    by_id = {i["id"]: i for i in out["items"]}
    assert by_id["main:DEMO-2"]["errors"] and by_id["main:DEMO-3"]["errors"] == []
    assert attention(env)["sync_failed"]["step"] == "rules"
    assert {r["work_id"] for r in table(env, "events")} == {"main:DEMO-3"}
    assert len(writes(env)) == 1 and writes(env)[0].argv[1] == "DEMO-3"
    set_live(env, "In Progress")  # the next run: the event is still due
    code, out, _ = run_sync(env, capsys)
    assert code == 0 and outcomes(env)["pr_opened"][0] == "applied"
    assert "sync_failed" not in attention(env)


def test_a_write_that_stays_stale_twice_is_transient_exit_12_and_planned_again(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    posted: list[tuple[str, dict[str, Any]]],
) -> None:
    env = rules_env(monkeypatch, fakes, tmp_path, MERGED_AUTO)
    seed(env, [PR(1, state="merged")], live="In Review")
    fakes.fail_error(
        "ticketctl",
        20,
        "refused",
        command="transition",
        argv_has=("--yes",),
        reason="stale_ticket",
        validate=False,
        first=True,
    )  # every write is stale
    code, out, err = run_sync(env, capsys)
    assert code == 12 and out["partial"] is True
    assert len(writes(env)) == 2  # once, planned again, once more: never a third time
    assert "pr_merged" not in outcomes(env)  # no outcome of the event, no post-status for it
    assert not any(p["outcome"] == "failed" for p in hooks(posted))
    error = out["errors"][0]
    assert error["step"] == "rules" and error["code"] == "lower_failed"
    assert attention(env)["sync_failed"] == {"step": "rules", "code": "stale_ticket"}
    assert "rule_failed" not in attention(env)  # transient: sync_failed shows it, not rule_failed
    fakes.reset_rules()
    quiet(env, live="In Review")
    fakes.respond("ticket-queue", "claims", payload=_claims(env))
    code, out, _ = run_sync(env, capsys)
    assert code == 0 and outcomes(env)["pr_merged"] == ("applied", None)
    assert "sync_failed" not in attention(env)


def _claims(env: StartEnv) -> dict[str, Any]:
    from tests.claimfix import entry, listing

    return listing(entry(KEY, holder=env.holder))


def test_a_transient_lower_failure_of_the_write_is_planned_again(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = rules_env(monkeypatch, fakes, tmp_path, MERGED_AUTO)
    seed(env, [PR(1, state="merged")], live="In Review")
    fakes.fail_exit("ticketctl", 12, "transition", argv_has=("--yes",), first=True, nth=1)
    code, out, _ = run_sync(env, capsys)
    assert code == 12 and "pr_merged" not in outcomes(env)  # nothing recorded for the event
    code, out, _ = run_sync(env, capsys)
    assert code == 0 and outcomes(env)["pr_merged"] == ("applied", None)


# --- permanent failures --------------------------------------------------------------------------


def test_a_permanent_refusal_is_recorded_failed_and_shown_as_rule_failed(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    posted: list[tuple[str, dict[str, Any]]],
) -> None:
    env = rules_env(monkeypatch, fakes, tmp_path, MERGED_AUTO)
    seed(env, [PR(1, state="merged")], live="In Review")
    fakes.fail_error(
        "ticketctl",
        20,
        "refused",
        command="transition",
        argv_has=("--dry-run",),
        reason="no_such_transition",
        validate=False,
        first=True,
        nth=1,
    )
    code, out, _ = run_sync(env, capsys)
    assert code == 0, out  # permanent: nothing for the next run to retry blindly
    assert outcomes(env)["pr_merged"] == ("failed", "no_such_transition")
    assert attention(env)["rule_failed"] == {"event": "pr_merged", "reason": "no_such_transition"}
    assert any(
        p["outcome"] == "failed" and p["reason"] == "no_such_transition" for p in hooks(posted)
    )
    (shown,) = [e for e in sync_item(out)["events"] if e["event"] == "pr_merged"]
    assert shown["outcome"] == "failed" and shown["reason"] == "no_such_transition"
    calls = len(
        env.fakes.calls(
            "ticketctl",
        )
    )
    run_sync(env, capsys)  # a retry-on-change outcome: unchanged rule and status, no new plan
    assert not [c for c in env.fakes.calls("ticketctl")[calls:] if c.command == ("transition",)]
    again = [p for h, p in posted if h == "post-attention" and p["reason"] == "rule_failed"]
    assert len(again) == 1  # the reason fired once for its addition, not once per run


def test_a_rule_edit_retries_a_permanent_failure_and_clears_rule_failed(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = rules_env(monkeypatch, fakes, tmp_path, MERGED_AUTO)
    seed(env, [PR(1, state="merged")], live="In Review")
    fakes.fail_error(
        "ticketctl",
        20,
        "refused",
        command="transition",
        argv_has=("--dry-run",),
        reason="no_such_transition",
        validate=False,
        first=True,
        nth=1,
    )
    run_sync(env, capsys)
    assert "rule_failed" in attention(env)
    cfg = Path(env.cfg)
    cfg.write_text(
        cfg.read_text(encoding="utf-8").replace("to: Done", "to: Closed"), encoding="utf-8"
    )
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and outcomes(env)["pr_merged"] == ("applied", None)
    assert "rule_failed" not in attention(env)
    assert any("--to=Closed" in w.argv for w in writes(env))


def test_a_veto_is_recorded_skipped_and_a_vetoed_merge_shows_rule_failed(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    posted: list[tuple[str, dict[str, Any]]],
) -> None:
    env = rules_env(monkeypatch, fakes, tmp_path, MERGED_AUTO)
    env.extra_args = ["--hook", "pre-transition=/bin/sh -c 'exit 1'"]
    seed(env, [PR(1, state="merged")], live="In Review")
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and writes(env) == []
    assert outcomes(env)["pr_merged"] == ("skipped", "vetoed")
    assert attention(env)["rule_failed"] == {"event": "pr_merged", "reason": "vetoed"}
    assert any(p["reason"] == "vetoed" for p in hooks(posted))


def test_an_escalation_by_a_hook_records_a_pending_record_with_the_hook_as_origin(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = rules_env(monkeypatch, fakes, tmp_path, MERGED_AUTO)
    env.extra_args = ["--hook", "pre-transition=/bin/sh -c 'exit 13'"]
    seed(env, [PR(1, state="merged")], live="In Review")
    code, out, _ = run_sync(env, capsys)
    assert code == 0 and writes(env) == []
    (record,) = [r for r in table(env, "pending") if r["action"] == "transition"]
    assert record["escalated_by"] == "pre-transition" and record["event"] == "pr_merged"
    assert outcomes(env)["pr_merged"] == ("pending", None)
    assert sync_item(out)["pending"] == [record["id"]]


# --- an item the ticket diverged from, hostile input ---------------------------------------------


def test_a_diverged_item_gets_no_ticket_write_and_no_ticket_read(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = rules_env(monkeypatch, fakes, tmp_path, BOTH)
    seed(env, [PR(1, state="merged")], live="In Review")
    env.store.conn.execute(
        "UPDATE work_items SET attention = ?",
        ('[{"reason":"ticket_diverged","detail":null,"since":"2026-12-07T11:00:00Z"}]',),
    )
    env.store.conn.commit()
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and env.fakes.calls("ticketctl") == []
    assert outcomes(env)["pr_opened"] == ("skipped", "item_diverged")
    assert outcomes(env)["pr_merged"] == ("skipped", "item_diverged")
    assert "rule_failed" not in attention(env)  # a final skip: only post-status


def test_hostile_ticket_status_text_never_becomes_another_option(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = rules_env(
        monkeypatch, fakes, tmp_path, "      pr_merged: {to: Done, confirm: auto}\n"
    )  # no guard: the live status is passed on as the value of one option
    hostile = "In Review --yes\n--to=Evil --assign none"
    seed(env, [PR(1, state="merged")], live=hostile)
    code, _, _ = run_sync(env, capsys)
    assert code == 0, code
    (sent,) = writes(env)
    assert f"--if-status={hostile}" in sent.argv
    assert [a for a in sent.argv if a.startswith("--to=")] == ["--to=Done"]
    assert sent.argv.count("--yes") == 1 and "--assign" not in sent.argv


def test_an_empty_ticket_status_never_passes_a_guard(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = rules_env(monkeypatch, fakes, tmp_path, MERGED_AUTO)
    seed(env, [PR(1, state="merged")], live="In Review")
    doc = ticket_doc(KEY, status="In Review")
    doc["tickets"][0]["status"] = {"category": "new", "name": ""}
    env.fakes.respond("ticketctl", "get", payload=doc, first=True, validate=False)
    code, _, _ = run_sync(env, capsys)
    assert code in (0, 12) and writes(env) == []
    assert outcomes(env).get("pr_merged", (None,))[0] in (None, "skipped")


def test_one_item_that_raises_does_not_stop_the_others(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from ticket_work.rulewrite import RuleWriter

    env = rules_env(monkeypatch, fakes, tmp_path, BOTH)
    seed(env, [PR(1)])
    add_second_item(env)
    original = RuleWriter.begin

    def begin(self: RuleWriter, *args: Any, **kw: Any) -> Any:
        if self.key == KEY:
            raise RuntimeError("boom")  # a bug while evaluating one item
        return original(self, *args, **kw)

    monkeypatch.setattr(RuleWriter, "begin", begin)
    code, out, _ = run_sync(env, capsys)
    assert code == 1  # every failure was internal
    by_id = {i["id"]: i for i in out["items"]}
    assert by_id["main:DEMO-2"]["errors"][0]["step"] == "rules"
    assert by_id["main:DEMO-3"]["errors"] == []
    got = {(r["work_id"], r["event"]): r["outcome"] for r in table(env, "events")}
    assert got[("main:DEMO-3", "pr_opened")] == "applied"
    assert ("main:DEMO-2", "pr_opened") not in got
    assert item(env)["phase"] == "in_review"
