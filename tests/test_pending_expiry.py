"""The expiry sweep (``pending.expire_due``, what ``sync`` calls) and the records that are not
pending starts."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.fakes import FakeTools
from tests.helpers import isolated_env
from tests.jobfix import RecordingRestorer
from tests.pendfix import ask_env, make_pending, reject, run
from tests.startfix import NOW, WORK_ID, StartEnv
from ticket_work import durations, pending, workstore
from ticket_work.claims import Claims
from ticket_work.gateway import Gateway
from ticket_work.leases import Leases


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    return ask_env(monkeypatch, fakes, tmp_path)


def sweeper(env: StartEnv) -> tuple[pending.PendingEnv, Leases]:
    gateway = Gateway(env={**isolated_env(env.tmp_path), "PATH": str(env.fakes.bin)})
    claims = Claims(gateway, env.state_dir, env.holder, actor="auto:sync")
    return pending.PendingEnv(env.store, claims, env.state_dir, "auto:sync"), Leases(env.store)


def later(monkeypatch: pytest.MonkeyPatch, **delta: float) -> None:
    moment = NOW + timedelta(**delta)
    monkeypatch.setattr(durations, "now", lambda: moment)


def add_record(env: StartEnv, action: str, *, event: str | None = None) -> str:
    with env.store.transaction() as conn:
        return workstore.insert_pending(
            conn,
            WORK_ID,
            action=action,
            actor="auto:cron",
            summary="a record",
            expires_in=timedelta(days=7),
            plan_sha256={},
            launch_sha256=None,
            details={},
            event=event,
            rule="r",
        )


def test_expire_due_expires_a_start_record_and_ends_the_item(
    monkeypatch: pytest.MonkeyPatch, env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    penv, leases = sweeper(env)
    assert pending.expire_due(penv, leases).expired == []  # not due yet
    later(monkeypatch, hours=24, seconds=1)
    report = pending.expire_due(penv, leases)
    assert report.expired == [pid] and report.skipped == [] and report.errors == []
    row = env.row()
    assert row is not None and row["phase"] == "failed" and row["restore_state"] == "done"
    assert row["cleanup_claim"] == "released"
    assert [p["status"] for p in env.pending()] == ["expired"]
    assert [json.loads(row["attention"])[0]["reason"]] == ["pending_expired"]
    hooks = [h for h, _ in env.outbox()]
    assert "post-attention" in hooks and "post-status" in hooks
    status = [p for h, p in env.outbox() if h == "post-status"][0]
    assert status["outcome"] == "failed" and status["reason"] == "expired"
    audit = [r for r in env.audit() if r["action"] == "pending_expire"]
    assert [r["result"] for r in audit] == ["attempted", "ok"] and audit[0]["actor"] == "auto:sync"
    assert len(env.calls("ticket-queue", "release")) == 1
    # a second sweep finds nothing
    assert pending.expire_due(penv, leases).expired == []
    assert len(env.calls("ticket-queue", "release")) == 1


def test_a_held_ticket_lease_skips_the_item(
    monkeypatch: pytest.MonkeyPatch, env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    make_pending(env, capsys)
    penv, leases = sweeper(env)
    later(monkeypatch, hours=25)
    with leases.acquire("ticket", WORK_ID, timeout=0.0):
        report = pending.expire_due(penv, leases)
    assert report.expired == [] and report.skipped == [(WORK_ID, "lease_held")]
    assert [p["status"] for p in env.pending()] == ["open"]
    assert pending.expire_due(penv, leases).expired != []  # the next sweep does it


def test_a_failed_claim_release_still_expires_and_keeps_the_flag_for_the_sweep(
    monkeypatch: pytest.MonkeyPatch, env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    make_pending(env, capsys)
    for command in ("release", "claims"):
        env.fakes.fail_error(
            "ticket-queue", 12, "lower_failed", "down", command=command, first=True
        )
    penv, leases = sweeper(env)
    later(monkeypatch, hours=25)
    assert len(pending.expire_due(penv, leases).expired) == 1
    row = env.row()
    assert row is not None and row["phase"] == "failed" and row["cleanup_claim"] == "held"


def test_a_transition_record_expires_alone_and_leaves_the_item_and_its_claim(
    monkeypatch: pytest.MonkeyPatch, env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.start(capsys, "--yes", f"main:{WORK_ID.split(':')[1]}")
    record = add_record(env, "transition", event="pr_merged")
    penv, leases = sweeper(env)
    later(monkeypatch, days=8)
    assert pending.expire_due(penv, leases).expired == [record]
    row = env.row()
    assert row is not None and row["phase"] == "starting" and row["cleanup_claim"] == "held"
    assert env.calls("ticket-queue", "release") == []
    assert [p["status"] for p in env.pending()] == ["expired"]


def test_a_launch_record_is_left_open_for_the_job_command(
    monkeypatch: pytest.MonkeyPatch, env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.start(capsys, "--yes", f"main:{WORK_ID.split(':')[1]}")
    record = add_record(env, "launch")
    penv, leases = sweeper(env)
    later(monkeypatch, days=8)
    report = pending.expire_due(penv, leases)
    assert report.expired == [] and report.skipped == [(WORK_ID, "launch")]
    assert [p["status"] for p in env.pending() if p["id"] == record] == ["open"]


def test_an_expired_start_record_whose_item_is_no_longer_pending_ends_only_the_record(
    monkeypatch: pytest.MonkeyPatch, env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    make_pending(env, capsys)
    env.store.conn.execute("UPDATE work_items SET phase = 'applying' WHERE id = ?", (WORK_ID,))
    env.store.conn.commit()
    penv, leases = sweeper(env)
    later(monkeypatch, hours=25)
    assert len(pending.expire_due(penv, leases).expired) == 1
    row = env.row()
    assert row is not None and row["phase"] == "applying" and row["cleanup_claim"] == "held"
    assert env.calls("ticket-queue", "release") == []


def test_a_record_that_changed_after_the_scan_is_left_alone(
    monkeypatch: pytest.MonkeyPatch, env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    penv, leases = sweeper(env)
    with leases.acquire("ticket", WORK_ID, timeout=0.0) as lease:
        assert pending.expire_record(penv, lease, pid) == "not_due"
        later(monkeypatch, hours=25)
        env.store.conn.execute("UPDATE pending SET status = 'rejected' WHERE id = ?", (pid,))
        env.store.conn.commit()
        assert pending.expire_record(penv, lease, pid) == "not_open"


def test_reject_closes_a_transition_record_without_touching_the_item(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.start(capsys, "--yes", f"main:{WORK_ID.split(':')[1]}")
    record = add_record(env, "transition", event="pr_merged")
    code, out = reject(env, capsys, record)
    assert code == 0 and out["claim_released"] is False and out["pending"]["status"] == "rejected"
    row = env.row()
    assert row is not None and row["phase"] == "starting" and row["cleanup_claim"] == "held"
    assert env.calls("ticket-queue", "release") == []


def test_confirm_of_a_transition_record_whose_rule_is_gone_rejects_it(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    """A ``transition`` record is confirmed through the rule write (``rulewrite``): the board of
    this environment has no ``pr_merged`` rule, so the record no longer applies."""
    env.start(capsys, "--yes", f"main:{WORK_ID.split(':')[1]}")
    record = add_record(env, "transition", event="pr_merged")
    code, out = run(env, capsys, "confirm", "--yes", record)
    assert code == 20 and out["error"]["reason"] == "precondition_failed"
    assert [p["status"] for p in env.pending() if p["id"] == record] == ["rejected"]


def test_a_launch_record_is_rejected_by_canceling_the_held_job(
    monkeypatch: pytest.MonkeyPatch, env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.start(capsys, "--yes", f"main:{WORK_ID.split(':')[1]}")
    env.customize(monkeypatch, restorer=RecordingRestorer())
    record = add_record(env, "launch")
    code, out = reject(env, capsys, record)
    assert code == 0 and out["pending"]["status"] == "rejected"
    assert len(env.calls("jobsctl", "cancel")) == 1


def test_a_hostile_summary_is_sanitized_in_the_text_listing(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    from ticket_work.cli import main

    pid = make_pending(env, capsys)
    hostile: Any = "\x1b[31mred\x1b[0m\nforged line\r"
    env.store.conn.execute("UPDATE pending SET summary = ? WHERE id = ?", (hostile, pid))
    env.store.conn.commit()
    assert main(["--config", env.cfg, "--actor", "human:t", "pending"]) == 0
    text = capsys.readouterr().out
    assert "\x1b" not in text and "\r" not in text and text.count("\n") == 1
