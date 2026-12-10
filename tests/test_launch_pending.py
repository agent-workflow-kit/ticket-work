"""The ``launch`` pending record: reject, expiry and confirm (docs/interface.md, Pending
confirmations), and the held job that confirm continues."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.confirmfix import person
from tests.fakes import FakeTools
from tests.jobfix import (
    AGENT,
    JOB,
    RecordingRestorer,
    add_job_item,
    agent_object,
    agent_result,
    attention_of,
    job_object,
    make_job_env,
    prime_job,
    row,
    run_job,
    write_artifact,
)
from tests.pendfix import run
from tests.startfix import KEY, WORK_ID, StartEnv, sample
from ticket_work import attention_store, workstore
from ticket_work.config import load_config
from ticket_work.confirm import TtyConfirmation
from ticket_work.gateway import Gateway
from ticket_work.hooks import Hooks
from ticket_work.leases import Leases
from ticket_work.pending import PendingEnv, expire_due
from ticket_work.pendingcmd import CommandArgs, Confirm
from ticket_work.start import Failure, StartOutput, new_services
from ticket_work.startseams import BasicConfirmation
from ticket_work.statedir import StateError
from ticket_work.store import Store


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    env = make_job_env(monkeypatch, fakes, tmp_path)
    add_job_item(env)
    prime_job(env)
    return env


def held(env: StartEnv, *, status: str = "held", attempt: int = 2) -> None:
    env.fakes.respond(
        "jobsctl",
        "show",
        payload=job_object(status, attempt=attempt),
        first=True,
        validate=False,
    )


def hold_launch(env: StartEnv, *, escalated_by: str | None = "pre-launch") -> str:
    with env.store.transaction() as conn:
        pid = workstore.insert_pending(
            conn,
            WORK_ID,
            action="launch",
            actor="human:t",
            summary="Launch for DEMO-2 needs a decision",
            expires_in=timedelta(days=7),
            plan_sha256={},
            launch_sha256="a" * 64,
            details={"job_id": JOB, "reason": "launch_escalated"},
            escalated_by=escalated_by,
        )
        attention_store.set_attention(
            conn, WORK_ID, "job_held", "launch_escalated", actor="auto:t", state_dir=env.state_dir
        )
    return pid


def cancels(env: StartEnv) -> list[Any]:
    return env.calls("jobsctl", "cancel")


def retries(env: StartEnv) -> list[Any]:
    return env.calls("jobsctl", "retry")


def status_of(env: StartEnv, pid: str) -> str:
    return [p["status"] for p in env.pending() if p["id"] == pid][0]


def customize(env: StartEnv, monkeypatch: pytest.MonkeyPatch, restorer: Any) -> None:
    env.customize(monkeypatch, restorer=restorer)


# --- reject ------------------------------------------------------------------------------------


def test_reject_cancels_the_job_and_restores_when_the_agent_never_ran(
    env: StartEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = hold_launch(env)
    restorer = RecordingRestorer()
    customize(env, monkeypatch, restorer)
    code, out = run(env, capsys, "reject", "--yes", pid)
    assert code == 0 and out["pending"]["status"] == "rejected"
    assert [c.argv[1] for c in cancels(env)] == [JOB]
    assert "--force" not in cancels(env)[0].argv
    assert len(restorer.requests) == 1
    request = restorer.requests[0]
    assert request.actor == "auto:ticket-work" and request.release.value == "plain"
    assert [r["result"] for r in env.audit() if r["action"] == "pending_reject"] == [
        "attempted",
        "ok",
    ]


def test_reject_only_cancels_when_the_agent_ran(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_job_env(monkeypatch, fakes, tmp_path)
    add_job_item(env, agent={"id": AGENT, "status": "parked", "needs_attention": None})
    prime_job(env)
    show = sample("agent-spawn/show/parked")
    show["agent"] = agent_object()
    show["runs"] = [
        {
            "run": 1,
            "csession_id": "cs-abcdefgh",
            "run_kind": "implement",
            "mode": "interactive",
            "promoted": False,
            "auto_resumed": False,
            "adopted_at": None,
            "ended_at": None,
            "first_working_at": None,
            "window": None,
            "outcome": agent_result()["run"],
        }
    ]
    fakes.respond("agent-spawn", "show", payload=show)
    pid = hold_launch(env)
    restorer = RecordingRestorer()
    customize(env, monkeypatch, restorer)
    code, out = run(env, capsys, "reject", "--yes", pid)
    assert code == 0 and out["pending"]["status"] == "rejected"
    assert len(cancels(env)) == 1 and restorer.requests == []
    assert "job_held" not in attention_of(env)
    assert row(env)["phase"] == "starting"


def test_reject_leaves_the_record_open_when_the_cancel_fails(
    env: StartEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = hold_launch(env)
    restorer = RecordingRestorer()
    customize(env, monkeypatch, restorer)
    env.fakes.fail_error("jobsctl", 12, "internal", command="cancel", validate=False)
    code, _ = run(env, capsys, "reject", "--yes", pid, schema=False)
    assert code == 12 and status_of(env, pid) == "open"
    assert restorer.requests == []
    assert [r["result"] for r in env.audit() if r["action"] == "pending_reject"] == [
        "attempted",
        "failed",
    ]


def test_reject_refuses_an_item_that_is_not_starting(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_job_env(monkeypatch, fakes, tmp_path)
    add_job_item(env, phase="working")
    prime_job(env)
    pid = hold_launch(env)
    code, out = run(env, capsys, "reject", "--yes", pid, schema=False)
    assert code == 20 and out["error"]["reason"] == "not_pending"
    assert cancels(env) == [] and status_of(env, pid) == "open"


def test_reject_dry_run_changes_nothing(env: StartEnv, capsys: pytest.CaptureFixture[str]) -> None:
    pid = hold_launch(env)
    code, out = run(env, capsys, "reject", "--yes", "--dry-run", pid)
    assert code == 0 and out["pending"]["status"] == "open"
    assert cancels(env) == [] and status_of(env, pid) == "open"


# --- expiry ------------------------------------------------------------------------------------


def expire(env: StartEnv, pid: str) -> None:
    with env.store.transaction() as conn:
        conn.execute("UPDATE pending SET expires = '2026-01-01T00:00:00Z' WHERE id = ?", (pid,))


def test_an_expired_launch_record_is_ended_by_the_sweep(env: StartEnv) -> None:
    pid = hold_launch(env)
    expire(env, pid)
    config = load_config(env.cfg)
    gateway = Gateway.from_config(config.data)
    store = Store.open("t")
    try:
        restorer = RecordingRestorer()
        penv = PendingEnv(
            store, None, env.state_dir, "auto:cron", (), gateway=gateway, restorer=restorer
        )
        report = expire_due(penv, Leases(store))
    finally:
        store.close()
    assert report.expired == [pid] and report.errors == []
    assert [c.argv[1] for c in cancels(env)] == [JOB]
    assert len(restorer.requests) == 1
    assert [r["result"] for r in env.audit() if r["action"] == "pending_expire"] == [
        "attempted",
        "ok",
    ]


def test_the_sweep_without_a_gateway_leaves_a_launch_record_open(env: StartEnv) -> None:
    pid = hold_launch(env)
    expire(env, pid)
    store = Store.open("t")
    try:
        report = expire_due(PendingEnv(store, None, env.state_dir, "auto:cron"), Leases(store))
    finally:
        store.close()
    assert report.skipped == [(WORK_ID, "launch")] and cancels(env) == []


def test_reject_of_an_expired_launch_record_expires_it_and_exits_20(
    env: StartEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = hold_launch(env)
    expire(env, pid)
    customize(env, monkeypatch, RecordingRestorer())
    code, out = run(env, capsys, "reject", "--yes", pid, schema=False)
    assert code == 20 and out["error"]["reason"] == "expired"
    assert status_of(env, pid) == "expired" and len(cancels(env)) == 1


# --- confirm -----------------------------------------------------------------------------------


def test_confirm_retries_the_held_job_with_its_attempt(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = hold_launch(env)
    held(env, attempt=3)
    env.fakes.respond("jobsctl", "retry", payload=job_object("queued", attempt=3), validate=False)
    code, out = run(env, capsys, "confirm", "--yes", pid)
    assert code == 0 and out["pending"]["status"] == "confirmed"
    (retry,) = retries(env)
    assert retry.argv[:4] == ("retry", JOB, "--attempt", "3")
    for forbidden in ("--force", "--yes", "--override-escalation"):
        assert forbidden not in retry.argv
    assert out["job"]["id"] == JOB
    assert "job_held" not in attention_of(env)
    details = json.loads(env.pending()[0]["details"])
    assert details["attempt"] == 3


def test_confirm_refuses_a_job_that_is_not_held_any_more(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = hold_launch(env)
    held(env, status="running")
    code, out = run(env, capsys, "confirm", "--yes", pid, schema=False)
    assert code == 20 and out["error"]["reason"] == "not_pending"
    assert retries(env) == [] and status_of(env, pid) == "open"


def test_a_failed_retry_opens_the_record_again(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = hold_launch(env)
    held(env)
    env.fakes.fail_error("jobsctl", 12, "internal", command="retry", validate=False)
    code, _ = run(env, capsys, "confirm", "--yes", pid, schema=False)
    assert code == 12 and status_of(env, pid) == "open"
    assert [r["result"] for r in env.audit() if r["action"] == "pending_confirm"] == [
        "attempted",
        "failed",
    ]


def test_confirm_refuses_an_item_that_is_not_starting(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_job_env(monkeypatch, fakes, tmp_path)
    add_job_item(env, phase="working")
    prime_job(env)
    pid = hold_launch(env)
    code, out = run(env, capsys, "confirm", "--yes", pid, schema=False)
    assert code == 20 and out["error"]["reason"] == "not_pending"


def test_confirm_dry_run_asks_and_changes_nothing(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = hold_launch(env)
    code, out = run(env, capsys, "confirm", "--yes", "--dry-run", pid)
    assert code == 0 and out["pending"]["status"] == "open"
    assert retries(env) == []


def confirm_with_dialog(env: StartEnv, pid: str, tty_path: str) -> StartOutput | Failure:
    config = load_config(env.cfg)
    gateway = Gateway.from_config(config.data)
    hooks = Hooks(gateway, config.data, cli_hooks=[], state_dir=env.state_dir)
    store = Store.open("t")
    try:
        services = new_services(
            config=config,
            gateway=gateway,
            hooks=hooks,
            actor="human:t",
            tty=True,
            state_dir=env.state_dir,
            store=store,
            executable=("/usr/bin/ticket-work",),
        )
        services.confirmation = TtyConfirmation(tty_path, None)
        command = Confirm(services, CommandArgs(id=pid))
        try:
            output = command.run()
        except Failure as exc:
            exc.after_print()
            return exc
        output.after_print()
        return output
    finally:
        store.close()


def renewals(env: StartEnv) -> list[Any]:
    return [c for c in env.calls("ticket-queue", "claim") if "--renew" in c.argv]


def test_a_dialog_yes_renews_the_claim_before_the_retry(env: StartEnv) -> None:
    pid = hold_launch(env)
    held(env)
    env.fakes.respond("jobsctl", "retry", payload=job_object("queued"), validate=False)
    from tests.claimfix import claim_answer

    env.fakes.respond(
        "ticket-queue", "claim", payload=claim_answer(KEY, holder=env.holder, renewed=True)
    )
    with person([b"y\n"]) as terminal:
        out = confirm_with_dialog(env, pid, terminal.path)
    assert isinstance(out, StartOutput) and out.exit_code == 0 and terminal.prompts == 1
    assert len(renewals(env)) == 1 and len(retries(env)) == 1
    order = [c.tool + " " + c.command[0] for c in env.fakes.calls()]
    assert order.index("ticket-queue claim") < order.index("jobsctl retry")


def test_a_no_at_the_dialog_declines_and_retries_nothing(env: StartEnv) -> None:
    pid = hold_launch(env)
    held(env)
    with person([b"n\n"]) as terminal:
        out = confirm_with_dialog(env, pid, terminal.path)
    assert isinstance(out, Failure) and out.reason == "declined"
    assert retries(env) == [] and status_of(env, pid) == "open" and renewals(env) == []


def test_a_claim_lost_during_the_dialog_rejects_the_record_and_cancels_the_job(
    env: StartEnv,
) -> None:
    pid = hold_launch(env)
    held(env)
    env.fakes.fail_error(
        "ticket-queue", 20, "refused", reason="claimed", command="claim", first=True
    )
    with person([b"y\n"]) as terminal:
        out = confirm_with_dialog(env, pid, terminal.path)
    assert isinstance(out, Failure) and out.reason == "claim_lost"
    assert retries(env) == [] and len(cancels(env)) == 1
    assert env.calls("ticket-queue", "release") == []  # the claim is not ours
    assert status_of(env, pid) == "rejected"
    assert json.loads(env.pending()[0]["details"])["rejected_by"] == "confirm_recheck"
    assert row(env)["phase"] == "starting"  # the Jobs step of sync restores it


# --- the job that confirm continues ------------------------------------------------------------


def test_a_confirmed_pre_launch_escalation_is_skipped_once_by_the_retried_job(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    marker = tmp_path / "hook-runs"
    hook = f"/bin/sh -c 'echo run >> {marker}; exit 13'"
    env = make_job_env(
        monkeypatch,
        fakes,
        tmp_path,
        extra=f'hooks:\n  pre-launch:\n    - {{cmd: "{hook}", timeout: 30}}\n',
    )
    add_job_item(env)
    prime_job(env)
    first = run_job(env)  # the hook escalates: a launch record, exit 13
    assert first.result == 13 and marker.read_text().count("run") == 1
    (record,) = env.pending()
    assert record["action"] == "launch" and record["escalated_by"] == "pre-launch"
    assert attention_of(env) == {"job_held": {"code": "launch_escalated"}}
    held(env, attempt=2)
    env.fakes.respond("jobsctl", "retry", payload=job_object("queued"), validate=False)
    code, _ = run(env, capsys, "confirm", "--yes", record["id"])
    assert code == 0
    env.fakes.respond("jobsctl", "show", payload=job_object(), first=True, validate=False)
    env.fakes.respond(
        "agent-spawn",
        "launch",
        payload=agent_result(artifact=write_artifact(tmp_path)),
        validate=False,
    )
    second = run_job(env)
    assert second.result == 0
    assert marker.read_text().count("run") == 1  # the hook did not run again
    assert len(env.calls("agent-spawn", "launch")) == 2  # the dry run and the launch
    # approval is for one run: a third run asks the hook again
    third = run_job(env)
    assert third.code in (0, 13, 12, 20)
    assert marker.read_text().count("run") == 2


def test_an_unconfirmed_record_does_not_skip_the_hook(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    marker = tmp_path / "hook-runs"
    hook = f"/bin/sh -c 'echo run >> {marker}; exit 13'"
    env = make_job_env(
        monkeypatch,
        fakes,
        tmp_path,
        extra=f'hooks:\n  pre-launch:\n    - {{cmd: "{hook}", timeout: 30}}\n',
    )
    add_job_item(env)
    prime_job(env)
    assert run_job(env).result == 13
    assert run_job(env).result == 13
    assert marker.read_text().count("run") == 2
    assert [p["status"] for p in env.pending()] == ["open", "open"]


def test_a_pre_launch_veto_with_an_agent_that_ran_sets_job_failed_and_exits_11(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = make_job_env(
        monkeypatch,
        fakes,
        tmp_path,
        extra="hooks:\n  pre-launch:\n    - {cmd: \"/bin/sh -c 'exit 1'\", timeout: 30}\n",
    )
    add_job_item(env, agent={"id": AGENT, "status": "parked", "needs_attention": None})
    prime_job(env)
    show = sample("agent-spawn/show/parked")
    show["agent"] = agent_object()
    show["runs"] = [
        {
            "run": 1,
            "csession_id": "cs-abcdefgh",
            "run_kind": "implement",
            "mode": "interactive",
            "promoted": False,
            "auto_resumed": False,
            "adopted_at": None,
            "ended_at": None,
            "first_working_at": None,
            "window": None,
            "outcome": agent_result()["run"],
        }
    ]
    fakes.respond("agent-spawn", "show", payload=show)
    restorer = RecordingRestorer()
    run = run_job(env, restorer=restorer)
    assert run.code == 11 and restorer.requests == []
    assert attention_of(env) == {"job_failed": {"code": "vetoed"}}


def test_a_pre_launch_veto_before_any_run_restores_the_start(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = make_job_env(
        monkeypatch,
        fakes,
        tmp_path,
        extra="hooks:\n  pre-launch:\n    - {cmd: \"/bin/sh -c 'exit 1'\", timeout: 30}\n",
    )
    add_job_item(env)
    prime_job(env)
    restorer = RecordingRestorer()
    run = run_job(env, restorer=restorer)
    assert run.code == 11 and len(restorer.requests) == 1
    assert env.calls("agent-spawn", "launch") == []


_ = (StateError, BasicConfirmation)
