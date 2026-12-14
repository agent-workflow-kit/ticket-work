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
    show_doc,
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


def hold_launch(
    env: StartEnv, *, escalated_by: str | None = "pre-launch", job_id: str = JOB
) -> str:
    with env.store.transaction() as conn:
        pid = workstore.insert_pending(
            conn,
            WORK_ID,
            action="launch",
            actor="human:t",
            summary="Launch for DEMO-2 needs a decision",
            # the clock here is frozen (tests.startfix.NOW) but a child process reads the real one:
            # a short window made the record expire in the child once the real date passed it
            expires_in=timedelta(days=3650),
            plan_sha256={},
            launch_sha256="a" * 64,
            details={"job_id": job_id, "reason": "launch_escalated"},
            escalated_by=escalated_by,
        )
        attention_store.set_attention(
            conn, WORK_ID, "job_held", "launch_escalated", actor="auto:t", state_dir=env.state_dir
        )
    return pid


def veto_hook(tmp_path: Path) -> str:
    """A ``pre-launch`` hook that records each run in a file and vetoes (exit 1)."""
    cmd = f"/bin/sh -c 'echo run >> {tmp_path / 'hook-runs'}; exit 1'"
    return f'hooks:\n  pre-launch:\n    - {{cmd: "{cmd}", timeout: 30}}\n'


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
    add_job_item(env, phase="merged")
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
    add_job_item(env, phase="merged")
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
    assert third.result == 13  # the hook escalated again
    assert marker.read_text().count("run") == 2
    assert sorted(p["status"] for p in env.pending()) == ["confirmed", "open"]  # a second record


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
    env = make_job_env(monkeypatch, fakes, tmp_path, extra=veto_hook(tmp_path))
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
    assert isinstance(run.result, Failure) and run.result.body["hook"] == "pre-launch"
    assert (tmp_path / "hook-runs").read_text().count("run") == 1  # the hook ran and vetoed
    assert attention_of(env) == {"job_failed": {"code": "vetoed"}}


def test_a_pre_launch_veto_before_any_run_restores_the_start(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = make_job_env(monkeypatch, fakes, tmp_path, extra=veto_hook(tmp_path))
    add_job_item(env)
    prime_job(env)
    restorer = RecordingRestorer()
    run = run_job(env, restorer=restorer)
    assert run.code == 11 and len(restorer.requests) == 1
    assert isinstance(run.result, Failure) and run.result.body["hook"] == "pre-launch"
    assert (tmp_path / "hook-runs").read_text().count("run") == 1  # the hook ran and vetoed
    assert env.calls("agent-spawn", "launch") == []


# --- the record is bound to the job it approves --------------------------------------------------


def confirm_record(env: StartEnv, pid: str) -> None:
    with env.store.transaction() as conn:
        workstore.update_pending(conn, pid, status="confirmed", resolved=workstore.now_ts())


def escalating_env(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path, **item: Any
) -> StartEnv:
    hook = f"/bin/sh -c 'echo run >> {tmp_path / 'hook-runs'}; exit 13'"
    env = make_job_env(
        monkeypatch,
        fakes,
        tmp_path,
        extra=f'hooks:\n  pre-launch:\n    - {{cmd: "{hook}", timeout: 30}}\n',
    )
    add_job_item(env, **item)
    prime_job(env)
    return env


def hook_runs(tmp_path: Path) -> int:
    marker = tmp_path / "hook-runs"
    return marker.read_text().count("run") if marker.exists() else 0


def test_a_confirmed_record_of_the_same_job_skips_the_hook_once(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = escalating_env(monkeypatch, fakes, tmp_path)
    confirm_record(env, hold_launch(env, job_id=JOB))
    env.fakes.respond(
        "agent-spawn",
        "launch",
        payload=agent_result(artifact=write_artifact(tmp_path)),
        validate=False,
    )
    assert run_job(env).result == 0
    assert hook_runs(tmp_path) == 0
    assert run_job(env).result == 13  # consumed: the next run asks again
    assert hook_runs(tmp_path) == 1


def test_a_confirmed_record_of_another_job_does_not_skip_the_hook(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = escalating_env(monkeypatch, fakes, tmp_path)
    confirm_record(env, hold_launch(env, job_id="jb-zzzzzzzz"))  # a stale record of an older job
    run = run_job(env)
    assert run.result == 13 and hook_runs(tmp_path) == 1
    assert env.calls("agent-spawn", "launch") == []
    details = json.loads([p for p in env.pending() if p["status"] == "confirmed"][0]["details"])
    assert not details.get("consumed")  # the stale record was not used up


@pytest.mark.parametrize("escalated_by", [None, "ticketctl", "post-launch"])
def test_a_confirmed_record_that_the_pre_launch_hook_did_not_escalate_does_not_skip_it(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path, escalated_by: str | None
) -> None:
    env = escalating_env(monkeypatch, fakes, tmp_path)
    confirm_record(env, hold_launch(env, escalated_by=escalated_by))
    assert run_job(env).result == 13
    assert hook_runs(tmp_path) == 1
    assert env.calls("agent-spawn", "launch") == []


# --- a launch record outside the phase starting ---------------------------------------------------


@pytest.mark.parametrize("phase", ["working", "in_review"])
def test_confirm_retries_the_held_job_of_a_working_item(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    phase: str,
) -> None:
    env = make_job_env(monkeypatch, fakes, tmp_path)
    add_job_item(env, phase=phase)
    prime_job(env)
    pid = hold_launch(env)
    held(env, attempt=2)
    env.fakes.respond("jobsctl", "retry", payload=job_object("queued"), validate=False)
    code, out = run(env, capsys, "confirm", "--yes", pid)
    assert code == 0 and out["pending"]["status"] == "confirmed"
    assert len(retries(env)) == 1 and "job_held" not in attention_of(env)


@pytest.mark.parametrize("phase", ["working", "in_review"])
def test_reject_cancels_the_job_of_a_working_item_and_restores_nothing(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    phase: str,
) -> None:
    """No agent is known (adoption finds none: it would read as never ran in ``starting``), yet a
    started item is never undone by a rejection: the job is canceled and ``job_held`` cleared."""
    env = make_job_env(monkeypatch, fakes, tmp_path)
    add_job_item(env, phase=phase)
    prime_job(env)
    pid = hold_launch(env)
    restorer = RecordingRestorer()
    customize(env, monkeypatch, restorer)
    code, out = run(env, capsys, "reject", "--yes", pid)
    assert code == 0 and out["pending"]["status"] == "rejected"
    assert [c.argv[1] for c in cancels(env)] == [JOB]
    assert restorer.requests == []
    assert "job_held" not in attention_of(env) and row(env)["phase"] == phase


@pytest.mark.parametrize("phase", ["working", "in_review"])
def test_the_sweep_cancels_the_job_of_a_working_item_when_the_record_expires(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path, phase: str
) -> None:
    env = make_job_env(monkeypatch, fakes, tmp_path)
    add_job_item(env, phase=phase)
    prime_job(env)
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
    assert [c.argv[1] for c in cancels(env)] == [JOB] and restorer.requests == []
    assert "job_held" not in attention_of(env)


# --- an agent whose state is unknown is never restored by a rejection -----------------------------


def test_reject_with_an_agent_whose_runs_are_unreadable_only_cancels(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_job_env(monkeypatch, fakes, tmp_path)
    add_job_item(env, agent={"id": AGENT, "status": "parked", "needs_attention": None})
    prime_job(env)
    fakes.respond("agent-spawn", "show", payload=show_doc(runs=None), validate=False)
    pid = hold_launch(env)
    restorer = RecordingRestorer()
    customize(env, monkeypatch, restorer)
    code, out = run(env, capsys, "reject", "--yes", pid)
    assert code == 0 and out["pending"]["status"] == "rejected"
    assert len(cancels(env)) == 1 and restorer.requests == []
    assert "job_held" not in attention_of(env) and row(env)["phase"] == "starting"


def test_reject_with_an_unreadable_adoption_only_cancels(
    env: StartEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fakes.fail_exit("agent-spawn", 12, "list", first=True)
    pid = hold_launch(env)
    restorer = RecordingRestorer()
    customize(env, monkeypatch, restorer)
    code, out = run(env, capsys, "reject", "--yes", pid)
    assert code == 0 and out["pending"]["status"] == "rejected"
    assert len(cancels(env)) == 1 and restorer.requests == []
    assert "job_held" not in attention_of(env)


# --- the window between marking the record confirmed and the retry --------------------------------


def test_a_crash_before_the_retry_leaves_a_confirmed_record_and_a_held_job(
    env: StartEnv, tmp_path: Path
) -> None:
    """The state the Repair step of ``sync`` (#31) must recover: the record is already
    ``confirmed`` (it approves the retried job), but ``jobsctl retry`` never ran."""
    import signal

    from tests.jobfix import child_cli

    pid = hold_launch(env)
    held(env, attempt=2)
    env.fakes.crash("before", "jobsctl", "retry", first=True)
    child = child_cli(env, "confirm", "--yes", pid, actor="human:t")
    try:
        assert child.wait(timeout=60) == -signal.SIGKILL
    finally:
        for stream in (child.stdout, child.stderr):
            if stream is not None:
                stream.close()
    assert status_of(env, pid) == "confirmed"
    assert [c.exit for c in retries(env)] == [None]  # the call started and never answered
    assert json.loads(env.pending()[0]["details"])["attempt"] == 2
    assert attention_of(env) == {"job_held": {"code": "launch_escalated"}}  # still held


_ = (StateError, BasicConfirmation)
