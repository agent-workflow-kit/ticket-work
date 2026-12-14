"""Review round 1 of the start order (#24): the re-plan of a later write, the apply failures that
must leave nothing landed (or the restore flow), the reporter rule at the repository level and the
rows of the interface that had no test."""

from __future__ import annotations

import json
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.fakes import FakeTools
from tests.helpers import isolated_env
from tests.startfix import (
    INSTANCE,
    KEY,
    ME,
    SHA_S,
    SHA_T2,
    SPRINT_STEPS,
    TRANSITION_STEPS,
    WORK_ID,
    StartEnv,
    add_answer,
    install_outbox_spy,
    job_for,
    make_env,
    plan_doc,
    result_doc,
    ticket_doc,
)
from tests.storefix import add_item
from tests.test_start_apply import (
    ASK_STARTED,
    Recorder,
    auto_request,
    capacity_payload,
    error_of,
    first_write_error,
    hook,
    released,
    script,
    sprint_env,
    ticket_stranger,
    unknown_outcome,
)
from tests.test_start_crash import alive, wait_for
from ticket_work import start as start_module
from ticket_work.startseams import BasicConfirmation, ConfirmRequest
from ticket_work.statedir import StateError

NEW_SPRINT_SHA = "e" * 64


@pytest.fixture(autouse=True)
def spy_outbox(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    return install_outbox_spy(monkeypatch)


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    return make_env(monkeypatch, fakes, tmp_path)


def moved(fakes: FakeTools, nth: int) -> None:
    """From the ``nth`` read on, the ticket is in the status the transition wrote."""
    fakes.respond(
        "ticketctl",
        "get",
        payload=ticket_doc(status="In Progress", assignee=ME),
        nth=nth,
        first=True,
    )


def stale_sprint(fakes: FakeTools, nth: int = 1) -> None:
    fakes.fail_error(
        "ticketctl",
        20,
        "stale_ticket",
        "moved",
        "sprint add",
        argv_has=("--yes",),
        nth=nth,
        first=True,
        reason="stale_ticket",
    )


def new_sprint_plan(fakes: FakeTools, nth: int) -> None:
    fakes.respond(
        "ticketctl",
        "sprint add",
        payload=plan_doc("sprint_add", SPRINT_STEPS, NEW_SPRINT_SHA),
        argv_has=("--dry-run",),
        nth=nth,
        first=True,
    )


def sprint_writes(env: StartEnv) -> list[Any]:
    return [c for c in env.calls("ticketctl", "sprint", "add") if "--yes" in c.argv]


def transition_writes(env: StartEnv) -> list[Any]:
    return [c for c in env.calls("ticketctl", "transition") if "--yes" in c.argv]


def steps_of(env: StartEnv) -> dict[str, str]:
    row = env.row()
    assert row is not None
    return {e["step"]: e["status"] for e in json.loads(row["steps"])}


def make_start(env: StartEnv, request: start_module.StartRequest, actor: str = "human:t") -> Any:
    """A ``Start`` with the services the CLI builds (the caller closes nothing: the store is the
    one of the test)."""
    from ticket_work.config import load_config
    from ticket_work.gateway import Gateway
    from ticket_work.hooks import Hooks
    from ticket_work.leases import Leases

    config = load_config(env.cfg)
    gateway = Gateway.from_config(config.data)
    services = start_module.new_services(
        config=config,
        gateway=gateway,
        hooks=Hooks(gateway, config.data, state_dir=env.state_dir),
        actor=actor,
        tty=False,
        state_dir=env.state_dir,
        store=env.store,
    )
    run = start_module.Start(services, request)
    run.lease = Leases(env.store).acquire("ticket", WORK_ID, timeout=1)
    return run


# --- item 1, 2, 3, 24: the re-plan of a later write ---------------------------------------------


def test_a_stale_sprint_write_after_a_landed_transition_is_planned_again_with_the_new_plan(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = sprint_env(monkeypatch, fakes, tmp_path)
    moved(fakes, 2)  # the live ticket is already in the started status
    stale_sprint(fakes)
    new_sprint_plan(fakes, 2)
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 0 and out["warnings"] == []
    writes = sprint_writes(env)
    assert [f"--expect-plan={SHA_S}" in w.argv for w in writes] == [True, False]
    assert f"--expect-plan={NEW_SPRINT_SHA}" in writes[1].argv
    assert len(transition_writes(env)) == 1 and len(env.calls("ticketctl", "get")) == 2
    row = env.row()
    assert row is not None and row["started_status"] == "In Progress"
    assert json.loads(row["intent"]) == {"assign": True, "sprint_id": 7}


@pytest.mark.parametrize(("exit_code", "detail"), [(1, "vetoed"), (13, "escalated")])
def test_a_later_write_whose_plan_changed_runs_the_pre_transition_hook_again(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    exit_code: int,
    detail: str,
) -> None:
    env = sprint_env(monkeypatch, fakes, tmp_path)
    count = tmp_path / "count"
    body = (
        f"n=$(/bin/cat {count} 2>/dev/null || echo 0); n=$((n+1)); echo $n > {count}; "
        f'if [ "$n" -ge 3 ]; then exit {exit_code}; fi; exit 0'
    )
    hook(env, "pre-transition", script(tmp_path, "h.sh", body))
    moved(fakes, 2)
    stale_sprint(fakes)
    new_sprint_plan(fakes, 2)
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 0 and out["warnings"][0]["code"] == "sprint_failed"
    assert count.read_text(encoding="utf-8").strip() == "3"
    assert len(sprint_writes(env)) == 1  # the second attempt is never sent
    row = env.row()
    assert row is not None and row["phase"] == "starting"
    assert json.loads(row["attention"])[0]["detail"] == {"code": detail}
    assert steps_of(env)["sprint_add"] == "failed"


def test_a_later_write_whose_plan_is_unchanged_runs_no_hook_again(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = sprint_env(monkeypatch, fakes, tmp_path)
    counter = tmp_path / "runs"
    hook(env, "pre-transition", f"echo x >> {counter}")
    moved(fakes, 2)
    stale_sprint(fakes)
    code, _ = env.start(capsys, f"main:{KEY}")
    assert code == 0
    assert counter.read_text(encoding="utf-8").count("x") == 2  # one per write, none again


def test_each_write_gets_its_own_single_replan(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = sprint_env(monkeypatch, fakes, tmp_path)
    env.customize(monkeypatch, tty=True)
    # the first write is stale and planned again, then the sprint write is stale and planned again
    fakes.fail_error(
        "ticketctl",
        20,
        "stale_ticket",
        "moved",
        "transition",
        argv_has=("--yes",),
        nth=1,
        first=True,
        reason="stale_ticket",
    )
    fakes.respond(
        "ticketctl",
        "transition",
        payload=plan_doc("transition", TRANSITION_STEPS, SHA_T2),
        argv_has=("--dry-run",),
        nth=2,
        first=True,
    )
    stale_sprint(fakes)
    moved(fakes, 3)
    new_sprint_plan(fakes, 3)
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 0 and out["warnings"] == [], out
    assert len(transition_writes(env)) == 2 and len(sprint_writes(env)) == 2
    assert f"--expect-plan={NEW_SPRINT_SHA}" in sprint_writes(env)[1].argv


def test_a_replan_that_cannot_read_the_ticket_is_a_sprint_failure(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = sprint_env(monkeypatch, fakes, tmp_path)
    stale_sprint(fakes)
    fakes.fail_error(
        "ticketctl", 12, "rate_limited", "slow down", "get", nth=2, first=True, retryable=True
    )
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 0 and [w["code"] for w in out["warnings"]] == ["sprint_failed"]
    row = env.row()
    assert row is not None and row["phase"] == "starting"
    assert [a["reason"] for a in json.loads(row["attention"])] == ["sprint_failed"]
    assert len(sprint_writes(env)) == 1
    assert steps_of(env)["sprint_add"] == "failed"


def test_a_replan_that_finds_the_sprint_already_set_marks_the_step_unchanged(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = sprint_env(monkeypatch, fakes, tmp_path)
    moved(fakes, 2)
    stale_sprint(fakes)
    fakes.respond(
        "ticketctl",
        "sprint add",
        payload=plan_doc("sprint_add", [], "f" * 64),
        argv_has=("--dry-run",),
        nth=2,
        first=True,
    )
    code, _ = env.start(capsys, f"main:{KEY}")
    assert code == 0 and len(sprint_writes(env)) == 1
    assert steps_of(env)["sprint_add"] == "unchanged"
    row = env.row()
    assert row is not None and json.loads(row["intent"])["sprint_id"] is None


# --- item 8, 22, 23: the re-plan of the first write ---------------------------------------------


def stale_first(fakes: FakeTools) -> None:
    fakes.fail_error(
        "ticketctl",
        20,
        "stale_ticket",
        "moved",
        "transition",
        argv_has=("--yes",),
        nth=1,
        first=True,
        reason="stale_ticket",
    )


def new_transition_plan(
    fakes: FakeTools, steps: list[dict[str, Any]] | None = None, *, gated: bool = True
) -> None:
    """The re-plan after a stale ticket prints another plan. A start that ends in a question makes
    the dry runs plan, before-confirm check (``--run-hooks``), re-plan, check of the new plan: the
    third and fourth answer with the new plan. With ``gated=False`` (a rule that is ``auto`` or an
    enforced gate hook: no check is made) the second one is the re-plan."""
    for nth in (3, 4) if gated else (2,):
        fakes.respond(
            "ticketctl",
            "transition",
            payload=plan_doc("transition", steps or TRANSITION_STEPS, SHA_T2),
            argv_has=("--dry-run",),
            nth=nth,
            first=True,
        )


def test_queue_full_is_carried_through_a_replan(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path, started=ASK_STARTED)
    env.prime()
    fakes.respond("jobsctl", "capacity", payload=capacity_payload(0))
    asked: list[ConfirmRequest] = []

    def yes(request: ConfirmRequest) -> bool:
        asked.append(request)
        return True

    env.customize(monkeypatch, tty=True, confirmation=BasicConfirmation(dialog=yes))
    stale_first(fakes)
    new_transition_plan(fakes)
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 0, out
    assert [r.queue_full for r in asked] == [True, True]
    assert [w["code"] for w in out["warnings"]] == ["queue_full"]


def test_a_replan_whose_plan_changed_and_whose_hook_vetoes_exits_11(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path)
    env.prime()
    env.customize(monkeypatch, tty=True)
    count = tmp_path / "count"
    body = (
        f"n=$(/bin/cat {count} 2>/dev/null || echo 0); n=$((n+1)); echo $n > {count}; "
        'if [ "$n" -ge 2 ]; then echo no >&2; exit 1; fi; exit 0'
    )
    hook(env, "pre-transition", script(tmp_path, "h.sh", body))
    stale_first(fakes)
    new_transition_plan(fakes, gated=False)
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 11 and error_of(out)["hook"] == "pre-transition"
    row = env.row()
    assert row is not None and row["phase"] == "failed" and row["restore_state"] == "done"
    assert row["cleanup_claim"] == "released" and len(released(env)) == 1
    assert len(transition_writes(env)) == 1


def test_a_replan_whose_plan_changed_and_whose_hook_escalates_records_a_pending_start(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path)
    env.prime()
    env.customize(monkeypatch, tty=True)
    count = tmp_path / "count"
    body = (
        f"n=$(/bin/cat {count} 2>/dev/null || echo 0); n=$((n+1)); echo $n > {count}; "
        'if [ "$n" -ge 2 ]; then exit 13; fi; exit 0'
    )
    hook(env, "pre-transition", script(tmp_path, "h.sh", body))
    stale_first(fakes)
    new_transition_plan(fakes, gated=False)
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 13 and out["pending"]["escalated_by"] == "pre-transition"
    row = env.row()
    assert row is not None and row["phase"] == "pending" and row["cleanup_claim"] == "held"
    assert json.loads(row["plan_sha256"]) == {"transition": SHA_T2}
    assert released(env) == [] and len(transition_writes(env)) == 1


def test_a_no_in_the_second_dialog_declines_with_nothing_landed(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path, started=ASK_STARTED)
    env.prime()
    answers = [True, False]
    env.customize(
        monkeypatch,
        tty=True,
        confirmation=BasicConfirmation(dialog=lambda request: answers.pop(0)),
    )
    stale_first(fakes)
    new_transition_plan(fakes)
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 20 and error_of(out)["reason"] == "declined"
    row = env.row()
    assert row is not None and row["phase"] == "failed" and row["restore_state"] == "done"
    assert len(released(env)) == 1 and len(transition_writes(env)) == 1


def test_a_gate_hook_that_allows_the_changed_plan_skips_the_second_dialog(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path, started=ASK_STARTED)
    env.prime()
    asked: list[ConfirmRequest] = []

    def dialog(request: ConfirmRequest) -> bool:
        asked.append(request)
        return True

    env.customize(monkeypatch, tty=True, confirmation=BasicConfirmation(dialog=dialog))
    hook(
        env,
        "pre-transition",
        script(tmp_path, "gate.sh", 'echo \'{"enforced": true, "decision": "allow"}\''),
    )
    stale_first(fakes)
    new_transition_plan(fakes, gated=False)
    code, _ = env.start(capsys, f"main:{KEY}")
    assert code == 0 and asked == []
    assert len(transition_writes(env)) == 2


def test_a_replan_replaces_the_stored_steps(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path)
    env.prime()
    env.customize(monkeypatch, tty=True)
    stale_first(fakes)
    new_transition_plan(
        fakes, [{"kind": "transition", "transition_id": "31", "to": "In Progress"}], gated=False
    )
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 0, out
    assert steps_of(env) == {"transition": "applied"}  # the assign step of the first plan is gone
    row = env.row()
    assert row is not None and json.loads(row["intent"])["assign"] is False


def test_an_automated_actor_at_a_terminal_is_never_asked_again_after_a_stale_ticket(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path)
    env.prime()
    env.customize(monkeypatch, tty=True)
    stale_first(fakes)
    code, out = env.start(capsys, f"main:{KEY}", actor="auto:cron")
    assert code == 20 and error_of(out)["reason"] == "stale_ticket"
    assert len(env.calls("ticketctl", "get")) == 1


# --- item 4: the signal handler stays active while the outbox is delivered ----------------------


def test_a_signal_during_the_outbox_delivery_stops_the_hook_group(
    env: StartEnv, tmp_path: Path
) -> None:
    env.prime()
    pidfile = tmp_path / "hook.pid"
    cmd = f"echo $$ > {pidfile}; exec /bin/sleep 120"
    child = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "ticket_work",
            *env.args("start", f"main:{KEY}"),
            "--hook",
            f"post-status={cmd}",
        ],
        env={
            **isolated_env(tmp_path),
            "PATH": str(env.fakes.bin),
            "TICKET_WORK_INSTANCE": INSTANCE,
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert wait_for(lambda: pidfile.exists() and pidfile.read_text(encoding="utf-8").strip())
        hook_pid = int(pidfile.read_text(encoding="utf-8").strip())
        assert alive(hook_pid)
        child.send_signal(signal.SIGTERM)
        child.communicate(timeout=60)
    finally:
        if child.poll() is None:
            child.kill()
            child.communicate(timeout=30)
    assert child.returncode == 128 + signal.SIGTERM
    assert wait_for(lambda: not alive(hook_pid), 15)


# --- item 5: the audit record that cannot be written ---------------------------------------------


def fail_begin(monkeypatch: pytest.MonkeyPatch, action: str) -> None:
    original = start_module.Attempt.begin

    def begin(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("action") == action:
            raise StateError("state_io", "the audit log cannot be written")
        return original(*args, **kwargs)

    monkeypatch.setattr(start_module.Attempt, "begin", staticmethod(begin))


def test_an_audit_record_that_cannot_be_written_leaves_nothing_landed(
    env: StartEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.prime()
    fail_begin(monkeypatch, "transition")
    result = env.run_api(start_module.StartRequest(key=f"main:{KEY}"))
    assert isinstance(result, start_module.Failure) and result.reason == "state_io"
    row = env.row()
    assert row is not None and row["phase"] == "failed" and row["restore_state"] == "done"
    assert row["cleanup_claim"] == "released" and len(released(env)) == 1
    assert transition_writes(env) == []


def test_an_audit_record_that_cannot_be_written_for_the_sprint_is_a_sprint_failure(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = sprint_env(monkeypatch, fakes, tmp_path)
    fail_begin(monkeypatch, "sprint_add")
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 0 and [w["code"] for w in out["warnings"]] == ["sprint_failed"]
    assert sprint_writes(env) == []
    row = env.row()
    assert row is not None and row["phase"] == "starting"
    assert json.loads(row["attention"])[0]["detail"] == {"code": "state_io"}


@pytest.mark.parametrize("landed", [False, True])
def test_an_audit_record_that_cannot_be_written_for_the_enqueue(
    env: StartEnv, monkeypatch: pytest.MonkeyPatch, landed: bool
) -> None:
    env.prime()
    restorer = Recorder("done")
    if not landed:
        env.fakes.respond(
            "ticketctl",
            "transition",
            payload=plan_doc("transition", [], "d" * 64),
            argv_has=("--dry-run",),
            first=True,
        )
    fail_begin(monkeypatch, "enqueue")
    result = env.run_api(start_module.StartRequest(key=f"main:{KEY}"), restorer=restorer)
    assert isinstance(result, start_module.Failure) and result.reason == "state_io"
    row = env.row()
    assert row is not None
    if landed:
        assert [r.cause for r in restorer.requests] == ["enqueue_failed"]
        assert row["phase"] == "applying"
    else:
        assert restorer.requests == []
        assert row["phase"] == "failed" and row["restore_state"] == "done"
        assert len(released(env)) == 1
    assert [c for c in env.calls("jobsctl", "add") if "--dry-run" not in c.argv] == []


# --- item 6: jobsctl add is classified like a ticketctl write ------------------------------------


def add_error(env: StartEnv, code: str) -> None:
    body = {
        "code": code,
        "message": "x",
        "reason": None,
        "retryable": code == "outcome_unknown",
        "outcome_unknown": code == "outcome_unknown",
        "details": {},
    }
    env.fakes.fail_exit(
        "jobsctl", 12, "add", nth=2, first=True, stdout=json.dumps({"error": body}), stderr=""
    )


@pytest.mark.parametrize("landed", [True, False])
@pytest.mark.parametrize(
    ("code", "cause", "result"),
    [("outcome_unknown", "outcome_unknown", "unknown"), ("partial", "partial", "partial")],
)
def test_an_add_that_may_have_created_the_job_is_never_a_nothing_landed(
    env: StartEnv,
    code: str,
    cause: str,
    result: str,
    landed: bool,
) -> None:
    env.prime()
    if not landed:
        env.fakes.respond(
            "ticketctl",
            "transition",
            payload=plan_doc("transition", [], "d" * 64),
            argv_has=("--dry-run",),
            first=True,
        )
    add_error(env, code)
    restorer = Recorder("deferred")
    outcome = env.run_api(start_module.StartRequest(key=f"main:{KEY}"), restorer=restorer)
    assert isinstance(outcome, start_module.Failure) and outcome.exit_code == 12
    assert [r.cause for r in restorer.requests] == [cause]
    row = env.row()
    assert row is not None and row["phase"] == "applying" and row["cleanup_claim"] == "held"
    assert released(env) == []
    audit = [r for r in env.audit() if r["action"] == "enqueue"]
    assert [r["result"] for r in audit] == ["attempted", result]


def test_an_add_that_fails_for_good_is_audited_with_its_reason(
    env: StartEnv,
) -> None:
    env.prime()
    env.fakes.fail_exit(
        "jobsctl",
        12,
        "add",
        nth=2,
        first=True,
        stdout=json.dumps({"error": {"code": "version_skew", "message": "x", "reason": None}}),
    )
    restorer = Recorder("done")
    outcome = env.run_api(start_module.StartRequest(key=f"main:{KEY}"), restorer=restorer)
    assert isinstance(outcome, start_module.Failure)
    audit = [r for r in env.audit() if r["action"] == "enqueue"]
    assert [r["result"] for r in audit] == ["attempted", "failed"]
    assert audit[1]["changed"] is False and audit[1]["reason"] == "version_skew"


def test_an_add_that_times_out_is_an_unknown_outcome_and_runs_the_restore_flow(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path, extra="sync:\n  call_timeout: 5s\n")
    env.prime()
    fakes.hang("jobsctl", "add", nth=2)
    restorer = Recorder("deferred")
    outcome = env.run_api(start_module.StartRequest(key=f"main:{KEY}"), restorer=restorer)
    assert isinstance(outcome, start_module.Failure)
    assert [r.cause for r in restorer.requests] == ["outcome_unknown"]
    audit = [r["result"] for r in env.audit() if r["action"] == "enqueue"]
    assert audit == ["attempted", "unknown"]
    assert released(env) == []


# --- item 7: a retry that answers unchanged landed the write -------------------------------------


def test_an_unknown_write_that_answers_unchanged_on_the_retry_is_applied(
    env: StartEnv,
) -> None:
    env.prime()
    unknown_outcome(env.fakes, "transition", nth=1)
    env.fakes.respond(
        "ticketctl",
        "transition",
        payload=result_doc("transition", result="unchanged"),
        argv_has=("--yes",),
        nth=2,
        first=True,
    )
    env.fakes.fail_exit(
        "jobsctl",
        12,
        "add",
        nth=2,
        first=True,
        stdout=json.dumps({"error": {"code": "version_skew", "message": "x", "reason": None}}),
    )
    restorer = Recorder("done")
    outcome = env.run_api(start_module.StartRequest(key=f"main:{KEY}"), restorer=restorer)
    assert isinstance(outcome, start_module.Failure)
    assert [r.cause for r in restorer.requests] == ["enqueue_failed"]  # something had landed
    row = env.row()
    assert row is not None and row["started_status"] == "In Progress"
    assert json.loads(row["intent"])["assign"] is True
    assert set(steps_of(env).values()) == {"applied"}
    results = [r["result"] for r in env.audit() if r["action"] == "transition"]
    assert results == ["attempted", "unknown", "attempted", "ok"]


# --- item 9: the reporter rule uses the repository-level mode ------------------------------------

REPO_ID = "host.example/org/repo"


def mode_config(global_mode: str, repo_mode: str) -> str:
    return (
        f"agent:\n  mode: {global_mode}\n"
        f"repos:\n  {REPO_ID}:\n    agent:\n      mode: {repo_mode}\n"
    )


def test_an_attended_repository_is_not_refused_for_an_untrusted_reporter(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path, extra=mode_config("headless", "interactive"))
    env.prime(ticket=ticket_stranger())
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 0, out
    row = env.row()
    assert row is not None and json.loads(row["settings"])["unattended"] is False


def test_an_unattended_repository_is_refused_for_an_untrusted_reporter_before_wtctl(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path, extra=mode_config("interactive", "headless"))
    env.prime(ticket=ticket_stranger())
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 20 and error_of(out)["reason"] == "untrusted_reporter"
    assert env.calls("wtctl", "locate") == [] and len(released(env)) == 1


# --- item 10: hostile ids in error details ------------------------------------------------------


def test_a_hostile_reporter_id_is_sanitized_and_capped_in_the_error(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    hostile = "acct-\x1b[31mred\x07" + "x" * 400
    env.prime()
    env.fakes.respond(
        "ticketctl",
        "get",
        payload=ticket_doc(reporter={"account_id": hostile, "display_name": "M"}),
        validate=False,
        first=True,
    )
    code, out = env.start(capsys, f"main:{KEY}", actor="auto:cron")
    assert code == 20 and error_of(out)["reason"] == "untrusted_reporter"
    shown = error_of(out)["details"]["reporter"]
    assert len(shown) <= 256 and "\x1b" not in shown and "\x07" not in shown


def test_a_hostile_job_id_is_sanitized_and_capped_in_the_error(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime()
    foreign = job_for(
        (
            "add",
            "--queue",
            "tickets",
            "--unique-key",
            f"ticket:{WORK_ID}",
            "--cwd",
            "/x",
            "--label",
            "a=1",
            "--",
            "echo",
            "hi",
        ),
        job_id="jb-\x1b[31m" + "y" * 400,
    )
    env.fakes.respond(
        "jobsctl",
        "add",
        payload=add_answer(foreign, created=False, dry_run=True),
        argv_has=("--dry-run",),
        validate=False,
        first=True,
    )
    code, out = env.start(capsys, f"main:{KEY}", schema=False)
    assert code == 20 and error_of(out)["reason"] == "job_key_taken"
    shown = error_of(out)["details"]["job_id"]
    assert len(shown) <= 256 and "\x1b" not in shown


# --- item 11: the foreground path needs a human --------------------------------------------------


def test_a_start_without_jobs_by_an_automated_actor_is_refused_before_any_call(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path, extra="jobs:\n  enabled: false\n")
    env.customize(monkeypatch, foreground=object())
    code, out = env.start(capsys, f"main:{KEY}", actor="auto:cron")
    assert code == 2 and error_of(out)["reason"] == "invalid_combination"
    assert fakes.calls() == []


# --- item 16: a transient failure of the first write ---------------------------------------------


def test_a_first_write_that_hangs_is_unknown_twice_and_runs_the_restore_flow(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path, extra="sync:\n  call_timeout: 5s\n")
    fakes.hang("ticketctl", "transition", argv_has=("--yes",))  # before the answers of prime
    env.prime()
    restorer = Recorder("deferred")
    result = env.run_api(start_module.StartRequest(key=f"main:{KEY}"), restorer=restorer)
    assert isinstance(result, start_module.Failure) and result.exit_code == 12
    audit = [r["result"] for r in env.audit() if r["action"] == "transition"]
    assert audit == ["attempted", "unknown", "attempted", "unknown"]
    assert [r.cause for r in restorer.requests] == ["outcome_unknown"]
    assert restorer.requests[0].release.value == "plain"
    assert released(env) == []
    assert len(transition_writes(env)) == 2
    row = env.row()
    assert row is not None and row["phase"] == "applying" and row["cleanup_claim"] == "held"
    assert steps_of(env)["transition"] == "unknown"


# --- item 17: a release that does not go through keeps the claim ---------------------------------


def refuse_release(env: StartEnv) -> None:
    env.fakes.fail_exit("ticket-queue", 22, "release", stdout="")


def test_a_failed_release_after_nothing_landed_keeps_the_claim_on_the_item(env: StartEnv) -> None:
    env.prime()
    first_write_error(env, 20, "precondition_failed", reason="precondition_failed")
    refuse_release(env)
    result = env.run_api(start_module.StartRequest(key=f"main:{KEY}"))
    assert isinstance(result, start_module.Failure) and result.reason == "precondition_failed"
    row = env.row()
    assert row is not None and row["phase"] == "failed" and row["restore_state"] == "done"
    assert row["cleanup_claim"] == "held" and row["claim"] is not None
    assert len(released(env)) == 1


@pytest.mark.parametrize(("release_fails", "expected"), [(True, "held"), (False, "released")])
def test_a_refusal_before_the_apply_releases_the_claim_of_a_stored_item_only_when_it_is_gone(
    env: StartEnv, release_fails: bool, expected: str
) -> None:
    add_item(
        env.store,
        WORK_ID,
        phase="failed",
        cleanup_claim="held",
        claim=json.dumps({"key": KEY, "site": "main"}),
    )
    env.prime(ticket=ticket_doc(status="Done"))  # not in started.from: refused at step 5
    if release_fails:
        refuse_release(env)
    result = env.run_api(start_module.StartRequest(key=f"main:{KEY}"))
    assert isinstance(result, start_module.Failure) and result.reason == "precondition_failed"
    row = env.row()
    assert row is not None and row["cleanup_claim"] == expected
    assert len(released(env)) == 1


# --- item 18: the release rows for an auto actor -------------------------------------------------


def expected_add_api(env: StartEnv, actor: str) -> tuple[str, ...]:
    """The argv ``jobsctl add`` gets from ``run_api`` (its executable is fixed)."""
    import os

    from ticket_work import jobspec

    spec = jobspec.build_spec(
        work_id=WORK_ID,
        key=KEY,
        queue="tickets",
        state_dir=env.state_dir,
        kill_grace="120s",
        pass_env=[],
        executable=("/usr/bin/ticket-work",),
        config_path=env.cfg,
        actor=actor,
        environ=os.environ,
    )
    return ("add", *spec.add_args()[1:])


def auto_env(env: StartEnv) -> None:
    env.next_claims()
    env.fakes.respond("jobsctl", "capacity", payload=capacity_payload(None))


def test_an_auto_start_whose_first_write_is_refused_releases_with_failed(env: StartEnv) -> None:
    env.prime()
    auto_env(env)
    first_write_error(env, 20, "precondition_failed", reason="precondition_failed")
    result = env.run_api(auto_request(), actor="auto:cron")
    assert isinstance(result, start_module.Failure) and result.reason == "precondition_failed"
    assert len(released(env)) == 1 and released(env)[0].count("--failed") == 1
    assert result.decision is not None
    assert result.decision.refused_key is True and result.decision.run_ends is False


def test_an_auto_start_whose_first_write_is_rate_limited_releases_plainly_and_ends_the_run(
    env: StartEnv,
) -> None:
    env.prime()
    auto_env(env)
    first_write_error(env, 12, "rate_limited", retryable=True)
    result = env.run_api(auto_request(), actor="auto:cron")
    assert isinstance(result, start_module.Failure) and result.exit_code == 12
    assert len(released(env)) == 1 and "--failed" not in released(env)[0]
    assert result.decision is not None and result.decision.run_ends is True


def test_an_auto_start_that_finds_its_own_job_is_already_started_and_releases_plainly(
    env: StartEnv,
) -> None:
    env.prime()
    auto_env(env)
    mine = add_answer(job_for(expected_add_api(env, "auto:cron")), created=False, dry_run=True)
    env.fakes.respond("jobsctl", "add", payload=mine, argv_has=("--dry-run",), first=True)
    result = env.run_api(auto_request(config_path=env.cfg), actor="auto:cron")
    assert isinstance(result, start_module.Failure) and result.reason == "already_started"
    assert len(released(env)) == 1 and "--failed" not in released(env)[0]
    assert result.decision is not None and result.decision.refused_key is True


@pytest.mark.parametrize("cause", ["outcome_unknown", "partial"])
def test_an_auto_restore_after_an_uncertain_write_releases_with_failed(
    env: StartEnv, cause: str
) -> None:
    env.prime()
    auto_env(env)
    restorer = Recorder("done")
    if cause == "outcome_unknown":
        unknown_outcome(env.fakes, "transition")
    else:
        partial = {
            **result_doc("transition", result="partial"),
            "steps": [
                {"kind": "assign", "status": "done"},
                {"kind": "transition", "status": "failed", "code": "rejected"},
            ],
        }
        first_write_error(env, 12, "partial", details={"result": partial})
    result = env.run_api(auto_request(), actor="auto:cron", restorer=restorer)
    assert isinstance(result, start_module.Failure) and result.exit_code == 12
    request = restorer.requests[0]
    assert request.cause == cause and request.actor == "auto:cron"
    # an unknown outcome is a retryable lower error (plain); a partial write is not (--failed)
    assert request.release.value == ("plain" if cause == "outcome_unknown" else "failed")
    assert result.decision is not None and result.decision.refused_key is False


# --- item 26: the gate and the capacity ---------------------------------------------------------


def test_the_capacity_is_read_from_our_queue_whatever_its_position(env: StartEnv) -> None:
    payload = capacity_payload(0)
    other = {**payload["queues"][0], "queue": "other", "effective_free": 5, "free": 5}
    payload["queues"] = [other, payload["queues"][0]]
    env.fakes.respond("jobsctl", "capacity", payload=payload)
    result = env.run_api(auto_request(), actor="auto:cron")
    assert result.exit_code == 22 and result.data["reason"] == "no_capacity"


def test_a_capacity_that_is_not_an_integer_is_unbounded(env: StartEnv) -> None:
    payload = capacity_payload(0)
    payload["queues"][0]["effective_free"] = True
    env.fakes.respond("jobsctl", "capacity", payload=payload, validate=False)
    run = make_start(env, auto_request(), actor="auto:cron")
    assert run.capacity() is None


# --- item 28: a keyless refusal when the claim was renewed ----------------------------------------


def test_a_renewed_claim_is_kept_when_the_item_it_belongs_to_says_released(env: StartEnv) -> None:
    from ticket_work.start import Candidate

    add_item(env.store, WORK_ID, phase="working", cleanup_claim="released")
    run = make_start(env, auto_request(), actor="auto:cron")
    cand = Candidate("main", KEY, WORK_ID, {"key": KEY}, True, None, False)
    failure = start_module.Failure.own(20, "refused", "x", reason="already_started")
    run._release_found(cand, failure)  # pyright: ignore[reportPrivateUsage]
    assert released(env) == []
    assert failure.decision is not None and failure.decision.mode.value == "none"


# --- review round 2: a retry after an unknown first send, and a job id that is missing -----------


def retry_error(env: StartEnv, kind: str) -> None:
    """The second ``--yes`` transition (the retry after the unknown first send) answers ``kind``."""
    if kind == "failed":
        env.fakes.fail_error(
            "ticketctl", 12, "rate_limited", "x", "transition",
            argv_has=("--yes",), nth=2, first=True, retryable=True,
        )  # fmt: skip
    elif kind == "stale":
        env.fakes.fail_error(
            "ticketctl", 20, "stale_ticket", "moved", "transition",
            argv_has=("--yes",), nth=2, first=True, reason="stale_ticket",
        )  # fmt: skip
    else:
        env.fakes.fail_error(
            "ticketctl", 20, "precondition_failed", "x", "transition",
            argv_has=("--yes",), nth=2, first=True, reason="precondition_failed",
        )  # fmt: skip


def fail_second_begin(monkeypatch: pytest.MonkeyPatch, action: str) -> None:
    original = start_module.Attempt.begin
    seen: list[str] = []

    def begin(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("action") == action:
            seen.append(action)
            if len(seen) == 2:
                raise StateError("state_io", "the audit log cannot be written")
        return original(*args, **kwargs)

    monkeypatch.setattr(start_module.Attempt, "begin", staticmethod(begin))


def assert_restored_as_unknown(env: StartEnv, restorer: Recorder) -> None:
    assert [r.cause for r in restorer.requests] == ["outcome_unknown"]
    row = env.row()
    assert row is not None and row["phase"] == "applying" and row["cleanup_claim"] == "held"
    assert released(env) == []
    assert steps_of(env)["transition"] == "unknown"


@pytest.mark.parametrize("auto", [False, True])
@pytest.mark.parametrize("kind", ["failed", "stale", "refused"])
def test_a_retry_that_fails_after_an_unknown_first_send_runs_the_restore_flow(
    env: StartEnv, kind: str, auto: bool
) -> None:
    env.prime()
    if auto:
        auto_env(env)
    unknown_outcome(env.fakes, "transition", nth=1)
    retry_error(env, kind)
    restorer = Recorder("deferred")
    request = auto_request() if auto else start_module.StartRequest(key=f"main:{KEY}")
    result = env.run_api(request, actor="auto:cron" if auto else "human:t", restorer=restorer)
    assert isinstance(result, start_module.Failure)
    assert_restored_as_unknown(env, restorer)


def test_an_unrecorded_retry_after_an_unknown_first_send_runs_the_restore_flow(
    env: StartEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.prime()
    unknown_outcome(env.fakes, "transition", nth=1)
    fail_second_begin(monkeypatch, "transition")
    restorer = Recorder("deferred")
    result = env.run_api(start_module.StartRequest(key=f"main:{KEY}"), restorer=restorer)
    assert isinstance(result, start_module.Failure)
    assert len(transition_writes(env)) == 1
    assert_restored_as_unknown(env, restorer)


def test_a_sprint_write_unknown_then_unrecorded_stays_unknown(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = sprint_env(monkeypatch, fakes, tmp_path)
    unknown_outcome(fakes, "sprint add", nth=1)
    fail_second_begin(monkeypatch, "sprint_add")
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 0 and [w["code"] for w in out["warnings"]] == ["sprint_failed"]
    assert steps_of(env)["sprint_add"] == "unknown"
    assert [a["status"] for a in out["applied"] if a["step"] == "sprint_add"] == ["unknown"]


def test_an_add_that_answers_ok_without_a_job_id_is_an_unknown_outcome(env: StartEnv) -> None:
    env.prime()
    env.fakes.respond(
        "jobsctl", "add", payload={"created": True}, validate=False, nth=2, first=True
    )
    restorer = Recorder("deferred")
    outcome = env.run_api(start_module.StartRequest(key=f"main:{KEY}"), restorer=restorer)
    assert isinstance(outcome, start_module.Failure)
    assert [r.cause for r in restorer.requests] == ["outcome_unknown"]
    row = env.row()
    assert row is not None and row["phase"] == "applying" and row["cleanup_claim"] == "held"
    assert released(env) == []
    audit = [r["result"] for r in env.audit() if r["action"] == "enqueue"]
    assert audit == ["attempted", "unknown"]
