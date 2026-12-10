"""The job command, round 1 of its review: the agent-state guard at every restore site, the kind
check, the order of the hooks and the reporter rule, a failed agent call, the audit result of a
finished run, and the process-level exit codes."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.fakes import FakeTools
from tests.jobfix import (
    AGENT,
    SETTINGS,
    RecordingRestorer,
    add_job_item,
    agent_object,
    agent_result,
    attention_of,
    child_job,
    job_object,
    launch_calls,
    make_job_env,
    prime_job,
    run_entry,
    run_job,
    show_doc,
    write_artifact,
)
from tests.startfix import KEY, WORK_ID, StartEnv, sample, ticket_doc
from ticket_work import workstore
from ticket_work.gateway import LowerFailure
from ticket_work.start import Failure

HOOK_MARKER = "hook-runs"


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    env = make_job_env(monkeypatch, fakes, tmp_path)
    add_job_item(env)
    prime_job(env)
    return env


@pytest.fixture
def children() -> Iterator[list[subprocess.Popen[str]]]:
    started: list[subprocess.Popen[str]] = []
    yield started
    for proc in started:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=30)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()


def failure_of(run: Any) -> Failure:
    assert isinstance(run.result, Failure), run.result
    return run.result


def stored_agent_env(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    *,
    extra: str = "",
    settings: dict[str, Any] | None = None,
    status: str = "parked",
) -> StartEnv:
    env = make_job_env(monkeypatch, fakes, tmp_path, extra=extra)
    add_job_item(
        env,
        agent={"id": AGENT, "status": status, "needs_attention": None},
        settings=settings,
    )
    prime_job(env)
    return env


def hook_config(tmp_path: Path, exit_code: int) -> str:
    hook = f"/bin/sh -c 'echo run >> {tmp_path / HOOK_MARKER}; exit {exit_code}'"
    return f'hooks:\n  pre-launch:\n    - {{cmd: "{hook}", timeout: 30}}\n'


def session_run() -> dict[str, Any]:
    return run_entry({**agent_result()["run"], "phase": "session"})


# --- the agent state at the five restore sites ---
# "unknown" (a failed or incomplete read of the agent) never restores anything: each site is
# driven to it by a different fault, and the start is left as it is.


def test_a_veto_with_an_unknown_agent_state_restores_nothing(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = stored_agent_env(monkeypatch, fakes, tmp_path, extra=hook_config(tmp_path, 1))
    fakes.respond("agent-spawn", "show", payload=show_doc(runs=None), validate=False)
    restorer = RecordingRestorer()
    run = run_job(env, restorer=restorer)
    assert run.code == 11 and failure_of(run).body["hook"] == "pre-launch"
    assert (tmp_path / HOOK_MARKER).exists()  # the hook really ran and vetoed
    assert restorer.requests == []
    assert attention_of(env) == {"job_failed": {"code": "vetoed"}}


def test_an_untrusted_reporter_with_an_unknown_agent_state_restores_nothing(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = stored_agent_env(monkeypatch, fakes, tmp_path, settings={"unattended": True})
    fakes.respond("agent-spawn", "show", payload=show_doc(runs=None), validate=False)
    fakes.respond(
        "ticketctl",
        "get",
        payload=ticket_doc(KEY, reporter={"account_id": "acct-stranger", "display_name": "S"}),
        first=True,
    )
    restorer = RecordingRestorer()
    run = run_job(env, restorer=restorer)
    assert run.code == 20 and failure_of(run).reason == "untrusted_reporter"
    assert restorer.requests == [] and launch_calls(env) == []


def refuse_the_dry_run(env: StartEnv) -> None:
    env.fakes.respond(
        "agent-spawn",
        "launch",
        sample="launch-dry-run/refused",
        code=20,
        argv_has=("--dry-run",),
        first=True,
    )


def fail_the_second_adoption(env: StartEnv) -> None:
    """The first adoption of the run (three ``list`` calls: with and without ``job=``, and the
    torn-down one) finds nothing; the one the restore decision runs (call 4 on) fails: the
    state is unknown."""
    env.fakes.fail_exit("agent-spawn", 12, "list", nth=4, first=True)


def test_a_failed_kind_check_with_an_unreadable_adoption_restores_nothing(env: StartEnv) -> None:
    refuse_the_dry_run(env)
    fail_the_second_adoption(env)
    restorer = RecordingRestorer()
    run = run_job(env, restorer=restorer)
    assert run.code == 12 and failure_of(run).details["cause"] == "kind_check"
    assert restorer.requests == [] and launch_calls(env) == []
    assert len(env.calls("agent-spawn", "list")) >= 4  # the failing call was reached


def test_a_failed_launch_with_an_unreadable_adoption_restores_nothing(env: StartEnv) -> None:
    env.fakes.fail_error("agent-spawn", 12, "failed", command="launch", validate=False)
    fail_the_second_adoption(env)
    restorer = RecordingRestorer()
    run = run_job(env, restorer=restorer)
    assert run.code == 12
    assert restorer.requests == [] and len(launch_calls(env)) == 1
    assert "job_failed" in attention_of(env)


def test_a_failed_resume_whose_agent_shows_no_runs_list_restores_nothing(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = stored_agent_env(monkeypatch, fakes, tmp_path)
    fakes.respond("agent-spawn", "show", payload=show_doc(runs=None), validate=False)
    fakes.fail_error("agent-spawn", 12, "failed", command="resume", validate=False)
    restorer = RecordingRestorer()
    run = run_job(env, restorer=restorer)
    assert run.code == 12 and restorer.requests == []
    assert "job_failed" in attention_of(env)


def test_a_failed_resume_whose_show_fails_afterwards_restores_nothing(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = stored_agent_env(monkeypatch, fakes, tmp_path)
    fakes.fail_exit("agent-spawn", 12, "show", nth=2, first=True)  # the state read
    fakes.respond("agent-spawn", "show", payload=show_doc(), validate=False)  # the lookup
    fakes.fail_error("agent-spawn", 12, "failed", command="resume", validate=False)
    restorer = RecordingRestorer()
    run = run_job(env, restorer=restorer)
    assert run.code == 12 and restorer.requests == []


def test_a_failed_resume_of_an_agent_that_never_ran_restores(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    """The positive twin of the tests above: the same flow with a provably never-run agent."""
    env = stored_agent_env(monkeypatch, fakes, tmp_path)
    fakes.respond("agent-spawn", "show", payload=show_doc(), validate=False)
    fakes.fail_error("agent-spawn", 12, "failed", command="resume", validate=False)
    restorer = RecordingRestorer()
    assert run_job(env, restorer=restorer).code == 12
    assert len(restorer.requests) == 1


@pytest.mark.parametrize("status", ["live", "launching"])
def test_an_agent_that_is_live_or_launching_is_never_a_never_ran_agent(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path, status: str
) -> None:
    """A wait that fails (here: a wait that printed nothing) must not undo the start of an agent
    that is running: its status is read, not only its empty run list."""
    env = stored_agent_env(monkeypatch, fakes, tmp_path, status=status)
    fakes.respond(
        "agent-spawn",
        "show",
        payload=show_doc(status=status, park_reason=None, attention=None),
        validate=False,
    )
    fakes.fail_exit("agent-spawn", 12, "wait", stdout="not json")
    restorer = RecordingRestorer()
    run = run_job(env, restorer=restorer)
    assert run.code == 12 and restorer.requests == []


# --- the kind check ---


def dry_run_answer(env: StartEnv, **change: Any) -> None:
    dry = sample("agent-spawn/launch-dry-run/default")
    for key, value in change.items():
        if key == "kind":
            dry["agent_settings"]["kind"] = value
        else:
            dry[key] = value
    env.fakes.respond(
        "agent-spawn", "launch", payload=dry, argv_has=("--dry-run",), first=True, validate=False
    )


@pytest.mark.parametrize(
    "change",
    [
        {"kind": "review"},
        {"reads_third_party": True},
        {"would_refuse": "third_party_cwd"},  # printed with exit 0: the plan alone is judged
    ],
)
def test_a_dry_run_that_does_not_describe_an_implement_run_launches_nothing(
    env: StartEnv, change: dict[str, Any]
) -> None:
    dry_run_answer(env, **change)
    restorer = RecordingRestorer()
    run = run_job(env, restorer=restorer)
    assert run.code == 12 and failure_of(run).details["cause"] == "kind_check"
    assert launch_calls(env) == [] and len(restorer.requests) == 1


def test_the_default_dry_run_passes_the_kind_check(env: StartEnv) -> None:
    dry_run_answer(env)  # no change: the guards above are not tripped by something else
    env.fakes.respond(
        "agent-spawn", "launch", payload=agent_result(artifact=write_artifact(env.tmp_path))
    )
    assert run_job(env).result == 0


def test_a_transient_failure_of_the_dry_run_stays_transient(env: StartEnv) -> None:
    env.fakes.fail_error(
        "agent-spawn", 12, "launch_failed", command="launch", argv_has=("--dry-run",), first=True
    )
    restorer = RecordingRestorer()
    run = run_job(env, restorer=restorer)
    failure = failure_of(run)
    assert run.code == 12 and failure.transient and failure.details["cause"] == "kind_check"
    assert launch_calls(env) == []
    assert [r.release.value for r in restorer.requests] == ["plain"]  # a retry may follow


def test_a_usage_error_of_the_dry_run_is_an_internal_error(env: StartEnv) -> None:
    env.fakes.fail_error(
        "agent-spawn",
        2,
        "usage",
        command="launch",
        argv_has=("--dry-run",),
        first=True,
        validate=False,
    )
    run = run_job(env, restorer=RecordingRestorer())
    assert run.code == 1 and failure_of(run).details["cause"] == "kind_check"
    assert launch_calls(env) == []


# --- the order of the hooks and the reporter rule ---


def test_a_live_agent_is_waited_on_without_a_hook_or_a_reporter_check(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = stored_agent_env(
        monkeypatch,
        fakes,
        tmp_path,
        extra=hook_config(tmp_path, 1),  # would veto
        settings={"unattended": True},
        status="live",
    )
    show = sample("agent-spawn/show/parked")
    show["agent"] = agent_object(status="live")
    fakes.respond("agent-spawn", "show", payload=show)
    fakes.respond(
        "ticketctl",
        "get",
        payload=ticket_doc(KEY, reporter={"account_id": "acct-stranger", "display_name": "S"}),
        first=True,
    )
    fakes.respond("agent-spawn", "wait", payload=agent_result(artifact=write_artifact(tmp_path)))
    run = run_job(env)
    assert run.result == 0
    assert not (tmp_path / HOOK_MARKER).exists()
    assert env.calls("ticketctl", "get") == [] and env.calls("ticketctl", "whoami") == []


def test_a_parked_agent_still_runs_the_hook_and_the_reporter_check_before_a_resume(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = stored_agent_env(
        monkeypatch, fakes, tmp_path, extra=hook_config(tmp_path, 1), settings={"unattended": True}
    )
    show = sample("agent-spawn/show/parked")
    show["agent"] = agent_object()
    show["runs"] = [session_run()]
    fakes.respond("agent-spawn", "show", payload=show)
    run = run_job(env)
    assert run.code == 11 and (tmp_path / HOOK_MARKER).exists()
    assert env.calls("agent-spawn", "resume") == []


# --- the unattended definition ---


def stranger(env: StartEnv) -> None:
    env.fakes.respond(
        "ticketctl",
        "get",
        payload=ticket_doc(KEY, reporter={"account_id": "acct-stranger", "display_name": "S"}),
        first=True,
    )


def test_an_auto_actor_is_unattended_even_when_the_stored_flag_is_false(
    env: StartEnv,
) -> None:
    """Unattended runs: a run is unattended when its mode is headless or its actor is an
    ``auto:`` actor; there is no other definition, so a stored ``false`` weakens nothing."""
    with env.store.transaction() as conn:
        workstore.update_item(
            conn, WORK_ID, settings={**SETTINGS, "actor": "auto:cron", "unattended": False}
        )
    stranger(env)
    restorer = RecordingRestorer()
    run = run_job(env, restorer=restorer)
    assert run.code == 20 and failure_of(run).reason == "untrusted_reporter"
    assert len(restorer.requests) == 1 and launch_calls(env) == []


def test_a_human_interactive_run_with_the_flag_false_is_not_checked(env: StartEnv) -> None:
    stranger(env)
    env.fakes.respond(
        "agent-spawn", "launch", payload=agent_result(artifact=write_artifact(env.tmp_path))
    )
    assert run_job(env).result == 0


# --- a failed agent call (rows 10 and 11) ---


def test_a_failed_agent_call_goes_through_row_10_and_restores_a_never_run_agent(
    env: StartEnv,
) -> None:
    restorer = RecordingRestorer()
    error = LowerFailure(
        code="lower_failed",
        message="agent-spawn did not finish",
        tool="agent-spawn",
        transient=True,
    )
    run = run_job(env, restorer=restorer, agent_error=error)
    assert run.code == 12 and failure_of(run).transient
    assert [r.release.value for r in restorer.requests] == ["plain"]
    launch = [r for r in env.audit() if r["action"] == "launch"]
    assert [r["result"] for r in launch] == ["attempted", "unknown"]  # it may have been sent
    assert list((env.state_dir / "prompts").iterdir()) == []


def test_a_permanent_agent_call_failure_is_audited_failed_and_restores(env: StartEnv) -> None:
    restorer = RecordingRestorer()
    error = LowerFailure(code="tool_missing", message="agent-spawn is missing", tool="agent-spawn")
    run = run_job(env, restorer=restorer, agent_error=error)
    assert run.code == 12 and len(restorer.requests) == 1
    assert restorer.requests[0].release.value == "failed"
    launch = [r for r in env.audit() if r["action"] == "launch"]
    assert [r["result"] for r in launch] == ["attempted", "failed"]


def test_a_failed_agent_call_after_a_run_started_sets_job_failed_and_restores_nothing(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = stored_agent_env(monkeypatch, fakes, tmp_path)
    show = sample("agent-spawn/show/parked")
    show["agent"] = agent_object()
    show["runs"] = [session_run()]
    fakes.respond("agent-spawn", "show", payload=show)
    restorer = RecordingRestorer()
    error = LowerFailure(
        code="lower_failed", message="timed out", tool="agent-spawn", transient=True
    )
    run = run_job(env, restorer=restorer, agent_error=error)
    assert run.code == 12 and restorer.requests == []
    assert attention_of(env) == {"job_failed": {"code": "lower_failed"}}


def test_a_failed_agent_call_with_an_unknown_agent_state_restores_nothing(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = stored_agent_env(monkeypatch, fakes, tmp_path)
    fakes.respond("agent-spawn", "show", payload=show_doc(runs=None), validate=False)
    restorer = RecordingRestorer()
    error = LowerFailure(
        code="lower_failed", message="timed out", tool="agent-spawn", transient=True
    )
    run = run_job(env, restorer=restorer, agent_error=error)
    assert run.code == 12 and restorer.requests == []
    assert "job_failed" in attention_of(env)


# --- the audit result of a finished call ---


@pytest.mark.parametrize(
    ("outcome", "code"),
    [
        ("exited-unreported", 14),
        ("killed", 15),
        ("timeout", 16),
        ("lost", 17),
        ("failed", 18),
    ],
)
def test_an_agent_that_ran_and_failed_is_audited_unknown_never_failed(
    env: StartEnv, outcome: str, code: int
) -> None:
    env.fakes.respond(
        "agent-spawn",
        "launch",
        payload=agent_result(outcome, code, report_status=None),
        code=code,
        validate=False,
    )
    assert run_job(env).result == code
    launch = [r for r in env.audit() if r["action"] == "launch"]
    assert [(r["result"], r["changed"]) for r in launch] == [("attempted", None), ("unknown", None)]


@pytest.mark.parametrize(("code", "result"), [(0, "ok"), (13, "ok")])
def test_a_finished_call_that_did_its_work_is_audited_ok(
    env: StartEnv, code: int, result: str
) -> None:
    if code == 0:
        payload = agent_result(artifact=write_artifact(env.tmp_path))
    else:
        payload = agent_result("blocked", 13, report_status="blocked", attention="blocked")
    env.fakes.respond("agent-spawn", "launch", payload=payload, code=code, validate=False)
    assert run_job(env).result == code
    launch = [r for r in env.audit() if r["action"] == "launch"]
    assert [(r["result"], r["changed"]) for r in launch] == [("attempted", None), (result, True)]


def test_a_launch_that_failed_before_a_run_is_audited_failed(env: StartEnv) -> None:
    env.fakes.fail_error("agent-spawn", 12, "failed", command="launch", validate=False)
    run_job(env, restorer=RecordingRestorer())
    launch = [r for r in env.audit() if r["action"] == "launch"]
    assert [(r["result"], r["changed"]) for r in launch] == [("attempted", None), ("failed", False)]


# --- the job as a process: exit codes and the --json answer ---


def finished(child: subprocess.Popen[str]) -> tuple[int, dict[str, Any]]:
    out, _ = child.communicate(timeout=120)
    return child.returncode, json.loads(out.strip().splitlines()[-1])


def test_a_done_job_exits_0_and_prints_its_outcome(
    env: StartEnv, children: list[subprocess.Popen[str]]
) -> None:
    env.fakes.respond(
        "agent-spawn", "launch", payload=agent_result(artifact=write_artifact(env.tmp_path))
    )
    child = child_job(env)
    children.append(child)
    assert finished(child) == (0, {"job": {"exit_code": 0, "outcome": "done"}})


def test_a_blocked_job_exits_13_and_prints_its_outcome(
    env: StartEnv, children: list[subprocess.Popen[str]]
) -> None:
    env.fakes.respond(
        "agent-spawn",
        "launch",
        payload=agent_result("blocked", 13, report_status="blocked", attention="blocked"),
        code=13,
        validate=False,
    )
    child = child_job(env)
    children.append(child)
    assert finished(child) == (13, {"job": {"exit_code": 13, "outcome": "blocked"}})


def test_a_failed_launch_exits_12_with_an_error_envelope(
    env: StartEnv, children: list[subprocess.Popen[str]]
) -> None:
    env.fakes.fail_error("agent-spawn", 12, "failed", command="launch", validate=False)
    child = child_job(env)
    children.append(child)
    code, out = finished(child)
    assert code == 12 and out["error"]["code"] == "lower_failed"
    assert out["error"]["tool"] == "agent-spawn"


def test_a_job_that_is_not_current_exits_20_with_its_reason(
    env: StartEnv, children: list[subprocess.Popen[str]]
) -> None:
    env.fakes.respond(
        "jobsctl", "show", payload=job_object(job_id="jb-bbbbbbbb"), first=True, validate=False
    )
    child = child_job(env)
    children.append(child)
    code, out = finished(child)
    assert code == 20 and out["error"]["reason"] == "not_current_job"
    assert launch_calls(env) == []
