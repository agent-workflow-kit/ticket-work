"""``confirm`` of a ``transition`` record of an active item: the dialog yes renews the claim first,
a claim that cannot be had again applies and releases nothing, and a rule that no longer applies
rejects the record (docs/interface.md, Pending confirmations)."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.confirmfix import person
from tests.fakes import FakeTools
from tests.pendfix import confirm, run
from tests.startfix import WORK_ID, StartEnv
from tests.stopfix import events, phase, prime_rule, releases, stop_env, writes
from tests.test_pending_dialog import confirm_api
from ticket_work import workstore
from ticket_work.leases import Leases
from ticket_work.pending import PendingEnv, expire_due
from ticket_work.start import Failure, StartOutput

OPENED = "      pr_opened: {to: In Review, from: [In Progress], confirm: ask}\n"
SHA_T = "a" * 64


def record_env(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    *,
    rule: str = OPENED,
    live: str = "In Progress",
    phase_name: str = "working",
) -> tuple[StartEnv, str]:
    env = stop_env(monkeypatch, fakes, tmp_path, rule=rule, phase=phase_name)
    prime_rule(env, live=live)
    with env.store.transaction() as conn:
        pid = workstore.insert_pending(
            conn,
            WORK_ID,
            action="transition",
            actor="auto:cron",
            summary="Apply the pr_opened rule",
            expires_in=timedelta(days=7),
            plan_sha256={"transition": SHA_T},
            launch_sha256=None,
            details={"event_key": "once", "writes": ["transition"], "changes": []},
            event="pr_opened",
            rule="pr_opened",
        )
        workstore.set_event(
            conn, WORK_ID, "pr_opened", "once", outcome="pending", pending_id=pid, rule="pr_opened"
        )
    return env, pid


def renewals(env: StartEnv) -> list[Any]:
    return [c for c in env.calls("ticket-queue", "claim") if "--renew" in c.argv]


def status_of(env: StartEnv, pid: str) -> str:
    return next(p["status"] for p in env.pending() if p["id"] == pid)


def test_yes_applies_a_record_of_an_active_item_without_a_renewal(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env, pid = record_env(monkeypatch, fakes, tmp_path)
    code, out = confirm(env, capsys, pid)
    assert code == 0, out
    assert out["pending"]["status"] == "confirmed"
    assert len(writes(env)) == 1 and renewals(env) == []  # --yes renews nothing more
    assert [(e["event"], e["outcome"]) for e in events(env)] == [("pr_opened", "applied")]
    assert phase(env) == "working"


def test_a_dialog_yes_renews_the_claim_before_the_write(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    from tests.claimfix import claim_answer
    from tests.startfix import KEY

    env, pid = record_env(monkeypatch, fakes, tmp_path)
    env.fakes.respond(
        "ticket-queue",
        "claim",
        payload=claim_answer(KEY, holder=env.holder, renewed=True),
        first=True,
    )
    with person([b"y\n"]) as terminal:
        out = confirm_api(env, pid, terminal.path)
    assert isinstance(out, StartOutput) and out.exit_code == 0 and terminal.prompts == 1
    (renew,) = renewals(env)
    assert renew.seq < writes(env)[0].seq
    assert status_of(env, pid) == "confirmed"


def test_a_claim_lost_during_the_dialog_applies_nothing_and_releases_nothing(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env, pid = record_env(monkeypatch, fakes, tmp_path)
    env.fakes.fail_error(
        "ticket-queue", 20, "refused", reason="claimed", command="claim", first=True
    )
    with person([b"y\n"]) as terminal:
        out = confirm_api(env, pid, terminal.path)
    assert isinstance(out, Failure) and out.exit_code == 20 and out.reason == "claim_lost"
    assert writes(env) == [] and releases(env) == []  # the claim is not ours
    assert status_of(env, pid) == "rejected"
    details = json.loads(next(p["details"] for p in env.pending() if p["id"] == pid))
    assert details["rejected_by"] == "confirm_recheck" and details["reason"] == "claim_lost"
    assert [e["outcome"] for e in events(env)] == ["declined"]
    row = env.row()
    assert row is not None and row["phase"] == "working"  # the item is not ended by this


def test_a_no_at_the_dialog_leaves_the_record_open(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env, pid = record_env(monkeypatch, fakes, tmp_path)
    with person([b"n\n"]) as terminal:
        out = confirm_api(env, pid, terminal.path)
    assert isinstance(out, Failure) and out.reason == "declined"
    assert writes(env) == [] and renewals(env) == [] and status_of(env, pid) == "open"


def test_a_rule_that_is_gone_rejects_the_record(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env, pid = record_env(monkeypatch, fakes, tmp_path, rule="")
    code, out = confirm(env, capsys, pid)
    assert code == 20 and out["error"]["reason"] == "precondition_failed"
    assert status_of(env, pid) == "rejected" and writes(env) == []


def test_a_record_of_a_diverged_item_is_rejected_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A divergence (recorded while the record waited) ends the ticket writes of the item: the
    record is rejected as ``item_diverged`` and nothing is written."""
    from ticket_work import attention_store

    env, pid = record_env(monkeypatch, fakes, tmp_path)
    with env.store.transaction() as conn:
        attention_store.set_attention(conn, WORK_ID, "ticket_diverged", "done", actor="auto:test")
    code, out = confirm(env, capsys, pid)
    assert code == 20 and out["error"]["reason"] == "precondition_failed"
    assert out["error"]["details"]["why"] == "item_diverged"
    assert status_of(env, pid) == "rejected" and writes(env) == [] and releases(env) == []
    details = json.loads(next(p["details"] for p in env.pending() if p["id"] == pid))
    assert details["rejected_by"] == "confirm_recheck" and details["reason"] == "item_diverged"


def test_a_from_that_no_longer_matches_rejects_the_record(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env, pid = record_env(monkeypatch, fakes, tmp_path, live="Blocked")
    code, out = confirm(env, capsys, pid)
    assert code == 20 and out["error"]["reason"] == "precondition_failed"
    assert status_of(env, pid) == "rejected" and writes(env) == []


def test_a_failed_write_leaves_the_record_open_and_the_event_pending(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env, pid = record_env(monkeypatch, fakes, tmp_path)
    env.fakes.fail_exit("ticketctl", 12, "transition", argv_has=("--yes",), first=True)
    code, _ = confirm(env, capsys, pid)
    assert code == 12 and status_of(env, pid) == "open"
    assert [e["outcome"] for e in events(env)] == ["pending"]


def test_an_expired_record_drops_its_event_so_the_next_evaluation_creates_it_again(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    from tests.pendfix import FAR_FUTURE

    del FAR_FUTURE
    env, pid = record_env(monkeypatch, fakes, tmp_path)
    env.store.conn.execute("UPDATE pending SET expires = '2020-01-01T00:00:00Z'")
    env.store.conn.commit()
    penv = PendingEnv(env.store, None, env.state_dir, "auto:sync")
    report = expire_due(penv, Leases(env.store))
    assert report.expired == [pid]
    assert status_of(env, pid) == "expired" and events(env) == []


def prechecks(env: StartEnv) -> list[Any]:
    return [c for c in env.calls("ticketctl", "transition") if "--run-hooks" in c.argv]


def test_a_dialog_confirm_is_gated_and_a_veto_leaves_the_record_open(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env, pid = record_env(monkeypatch, fakes, tmp_path)
    env.fakes.fail_error(
        "ticketctl",
        11,
        "vetoed",
        "vetoed (dry run)",
        "transition",
        argv_has=("--run-hooks",),
        first=True,
        details={"hook": "pre-transition", "hook_stderr": "frozen"},
    )
    with person([b"y\n"]) as terminal:
        out = confirm_api(env, pid, terminal.path)
        assert terminal.prompts == 0
    assert isinstance(out, Failure) and out.exit_code == 11
    assert out.body["hook_stderr"] == "frozen" and len(prechecks(env)) == 1
    assert writes(env) == [] and status_of(env, pid) == "open"


def test_a_dialog_confirm_is_gated_and_an_escalation_leaves_the_record_open(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env, pid = record_env(monkeypatch, fakes, tmp_path)
    env.fakes.fail_error(
        "ticketctl",
        13,
        "escalated",
        "escalated (dry run)",
        "transition",
        argv_has=("--run-hooks",),
        first=True,
        details={"hook": "pre-transition"},
    )
    with person([b"y\n"]) as terminal:
        out = confirm_api(env, pid, terminal.path)
        assert terminal.prompts == 0
    assert not isinstance(out, Failure) and out.exit_code == 13
    assert len(prechecks(env)) == 1 and writes(env) == [] and status_of(env, pid) == "open"


@pytest.mark.parametrize("actor", ["auto:cron", "human:t"])
def test_confirm_on_rows_5_and_8_makes_no_precheck_and_is_human_only(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    actor: str,
) -> None:
    env, pid = record_env(monkeypatch, fakes, tmp_path)
    env.fakes.fail_error(  # would replace human_only if the gate were run
        "ticketctl",
        11,
        "vetoed",
        "vetoed (dry run)",
        "transition",
        argv_has=("--run-hooks",),
        first=True,
        details={"hook": "pre-transition", "hook_stderr": "frozen"},
    )
    code, out = run(env, capsys, "confirm", pid, actor=actor)  # auto: row 5; no terminal: row 8
    assert code == 2 and out["error"]["reason"] == "human_only"
    assert prechecks(env) == [] and writes(env) == [] and status_of(env, pid) == "open"
