"""The job command as a process: signals at each step, force-cancel, crash injection at each step
and the foreground run of ``start``. Every process the test starts is recorded (its pid, and for a
fake the start time of the call log) and exactly those pids are stopped at teardown; nothing is
killed by name or pattern."""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.fakes import FakeTools
from tests.helpers import isolated_env
from tests.jobfix import (
    AGENT,
    TOKEN,
    add_job_item,
    agent_object,
    agent_result,
    attention_of,
    child_job,
    launch_calls,
    make_job_env,
    prime_job,
    row,
    run_entry,
    run_job,
    write_artifact,
)
from tests.startfix import INSTANCE, KEY, StartEnv, make_env, sample
from ticket_work import prompt

pytestmark = pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    env = make_job_env(monkeypatch, fakes, tmp_path)
    add_job_item(env)
    prime_job(env)
    return env


@pytest.fixture
def children() -> Iterator[list[subprocess.Popen[str]]]:
    """The processes of this test: exactly these are stopped at teardown (the pids are ours)."""
    started: list[subprocess.Popen[str]] = []
    yield started
    for proc in started:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=30)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()


def alive(pid: int, start: str | None) -> bool:
    from tests.fakebin import fakecore

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return start is None or fakecore._start_time(pid) == start  # pyright: ignore[reportPrivateUsage]


def wait_for(predicate: Any, what: str, seconds: float = 40.0) -> Any:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        found = predicate()
        if found:
            return found
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


def running_agent_calls(env: StartEnv) -> list[Any]:
    return [
        c
        for c in env.fakes.calls("agent-spawn")
        if c.command == ("launch",) and "--dry-run" not in c.argv and c.exit is None
    ]


def gone(pids: list[tuple[int, str | None]]) -> bool:
    return all(not alive(pid, start) for pid, start in pids)


def wait_gone(pids: list[tuple[int, str | None]]) -> None:
    wait_for(lambda: gone(pids), "the fake processes to stop", 30)


# --- signals ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sig", "code"),
    [(signal.SIGTERM, 143), (signal.SIGHUP, 129)],
)
@pytest.mark.parametrize("ignore_term", [False, True])
def test_a_signal_during_the_agent_call_stops_the_agent_call_and_cleans_up(
    env: StartEnv,
    children: list[subprocess.Popen[str]],
    sig: signal.Signals,
    code: int,
    ignore_term: bool,
) -> None:
    env.fakes.hang("agent-spawn", "launch", ignore_sigterm=ignore_term)
    child = child_job(env)
    children.append(child)
    calls = wait_for(lambda: running_agent_calls(env), "the agent call")
    pids = [(c.pid, c.start_time) for c in calls]
    before = row(env)
    child.send_signal(sig)
    assert child.wait(timeout=60) == code
    wait_gone(pids)
    assert os.listdir(env.state_dir / "prompts") == []  # the prompt files are deleted
    after = row(env)
    assert after["phase"] == "starting" and after["job"] == before["job"]
    assert after["agent"] is None and attention_of(env) == {}  # no restore, no attention
    audit = [r for r in env.audit() if r["action"] == "launch"]
    assert [r["result"] for r in audit] == ["attempted", "unknown"]  # may have run: unknown


def test_a_signal_while_a_pre_launch_hook_runs_stops_the_hook(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    children: list[subprocess.Popen[str]],
) -> None:
    pidfile = tmp_path / "hook.pid"
    hook = f"/bin/sh -c 'echo $$ > {pidfile}; exec /bin/sleep 120'"
    env = make_job_env(
        monkeypatch,
        fakes,
        tmp_path,
        extra=f'hooks:\n  pre-launch:\n    - {{cmd: "{hook}", timeout: 300}}\n',
    )
    add_job_item(env)
    prime_job(env)
    child = child_job(env)
    children.append(child)
    wait_for(pidfile.exists, "the hook")
    wait_for(lambda: pidfile.read_text().strip(), "the hook pid")
    hook_pid = int(pidfile.read_text().strip())
    child.send_signal(signal.SIGTERM)
    assert child.wait(timeout=60) == 143
    wait_for(lambda: not alive(hook_pid, None), "the hook to stop", 30)
    assert env.calls("agent-spawn", "launch") == []
    assert row(env)["phase"] == "starting"


def test_force_cancel_leaves_the_item_for_sync_and_a_rerun_adopts_the_agent(
    env: StartEnv, children: list[subprocess.Popen[str]]
) -> None:
    """SIGKILL (jobsctl cancel --force) cannot be handled: the agent call keeps running until the
    test stops exactly its logged pid; nothing was restored or stored, the audit pair is open."""
    env.fakes.hang("agent-spawn", "launch")
    child = child_job(env)
    children.append(child)
    calls = wait_for(lambda: running_agent_calls(env), "the agent call")
    child.kill()
    assert child.wait(timeout=30) == -signal.SIGKILL
    env.fakes.stop_leftovers()
    wait_gone([(c.pid, c.start_time) for c in calls])
    after = row(env)
    assert (
        after["phase"] == "starting" and after["agent"] is None and after["restore_state"] == "none"
    )
    results = [r["result"] for r in env.audit() if r["action"] == "launch"]
    assert results == ["attempted"]  # no outcome record: the pair reads as unknown
    # the prompt files stay (a SIGKILL cannot delete them); they are private and swept by sync
    left = os.listdir(env.state_dir / "prompts")
    assert left and all(
        (env.state_dir / "prompts" / n).stat().st_mode & 0o777 == 0o600 for n in left
    )


# --- crash injection at each step ----------------------------------------------------------------

# (when, tool, command, argv_has, nth): ``nth`` counts the calls that match tool, command and
# argv_has; the real launch is the 2nd ``launch`` call (the 1st is the dry run of the kind check)
CRASH_STEPS: list[tuple[str, str, str, tuple[str, ...], int | None]] = [
    ("before", "jobsctl", "show", (), None),
    ("after", "jobsctl", "show", (), None),
    ("before", "ticketctl", "get", (), None),
    ("before", "agent-spawn", "list", (), None),
    ("before", "agent-spawn", "launch", ("--dry-run",), None),
    ("after", "agent-spawn", "launch", ("--dry-run",), None),
    ("before", "agent-spawn", "launch", (), 2),
]


@pytest.mark.parametrize(("when", "tool", "command", "argv_has", "nth"), CRASH_STEPS)
def test_a_crash_at_each_step_before_the_launch_leaves_a_state_a_rerun_converges_from(
    env: StartEnv,
    children: list[subprocess.Popen[str]],
    when: str,
    tool: str,
    command: str,
    argv_has: tuple[str, ...],
    nth: int | None,
) -> None:
    env.fakes.crash(when, tool, command, argv_has=argv_has, nth=nth, first=True)
    child = child_job(env)
    children.append(child)
    assert child.wait(timeout=60) == -signal.SIGKILL
    env.fakes.reset_rules()
    prime_job(env)
    env.fakes.respond(
        "agent-spawn", "launch", payload=agent_result(artifact=write_artifact(env.tmp_path))
    )
    assert sqlite3.connect(env.state_dir / "state.db").execute(
        "PRAGMA integrity_check"
    ).fetchone() == ("ok",)
    assert row(env)["phase"] == "starting" and row(env)["agent"] is None
    if nth == 2:  # the crash was in the real launch call: it was reached and did not answer
        assert [c.argv for c in launch_calls(env)] != []
    run = run_job(env)  # the lease of the dead process is taken over
    assert run.result == 0
    # exactly one launch answered: a crash before the real launch left none, a rerun makes one
    assert len([c for c in launch_calls(env) if c.exit == 0]) == 1


def test_a_crash_after_the_launch_answered_never_launches_a_second_agent(
    env: StartEnv, children: list[subprocess.Popen[str]]
) -> None:
    env.fakes.crash(
        "after",
        "agent-spawn",
        "launch",
        argv_has=("--wait",),
        nth=2,  # the dry run of the kind check carries the same flags: the 2nd call is the launch
        first=True,
        payload=agent_result(artifact=write_artifact(env.tmp_path)),
    )
    child = child_job(env)
    children.append(child)
    assert child.wait(timeout=60) == -signal.SIGKILL
    assert row(env)["agent"] is None  # the agent exists but its id was not stored yet
    assert len(launch_calls(env)) == 1
    # a rerun: adoption finds the agent by its labels and the stored run facts say it is parked
    env.fakes.reset_rules()
    prime_job(env)
    env.fakes.respond("agent-spawn", "list", payload={"agents": [agent_object()]}, first=True)
    env.fakes.respond(
        "wtctl", "show", payload={**sample("wtctl/show/default"), "branch": row(env)["branch"]}
    )
    show = sample("agent-spawn/show/parked")
    show["agent"] = agent_object()
    env.fakes.respond("agent-spawn", "show", payload=show)
    env.fakes.respond(
        "agent-spawn", "resume", payload=agent_result(artifact=write_artifact(env.tmp_path))
    )
    run = run_job(env)
    assert run.result == 0
    assert len(launch_calls(env)) == 1  # still the one launch of the crashed run
    assert len(env.calls("agent-spawn", "resume")) == 1
    assert json.loads(row(env)["agent"])["id"] == AGENT


# the crashes inside ticket-work itself, after the agent answered: (method, when, outcome of the
# answer). The child kills itself at the entry (``before``) or at the return (``after``) of the
# method; nothing is killed from outside.
INTERNAL_CRASHES = [
    ("_store_result", "after", "done"),
    ("_done", "before", "done"),
    ("_set_attention", "after", "timeout"),
]


@pytest.mark.parametrize(("method", "when", "outcome"), INTERNAL_CRASHES)
def test_a_crash_after_the_agent_answered_leaves_the_agent_for_a_rerun_to_resume(
    env: StartEnv,
    children: list[subprocess.Popen[str]],
    method: str,
    when: str,
    outcome: str,
) -> None:
    code = 0 if outcome == "done" else 16
    answer = (
        agent_result(artifact=write_artifact(env.tmp_path))
        if outcome == "done"
        else agent_result("timeout", 16, report_status=None)
    )
    env.fakes.respond("agent-spawn", "launch", payload=answer, code=code, validate=False)
    child = child_job(env, crash_in=(method, when))
    children.append(child)
    assert child.wait(timeout=60) == -signal.SIGKILL
    assert len([c for c in launch_calls(env) if c.exit == code]) == 1  # the agent did answer
    assert sqlite3.connect(env.state_dir / "state.db").execute(
        "PRAGMA integrity_check"
    ).fetchone() == ("ok",)
    assert json.loads(row(env)["agent"])["id"] == AGENT  # stored with the result, first
    # the rerun finds the stored agent, parked after a run: it resumes, never launches again
    env.fakes.reset_rules()
    prime_job(env)
    show = sample("agent-spawn/show/parked")
    show["agent"] = agent_object()
    show["runs"] = [run_entry({**agent_result()["run"], "phase": "session"})]
    env.fakes.respond("agent-spawn", "show", payload=show)
    env.fakes.respond("agent-spawn", "resume", payload=answer, code=code, validate=False)
    run = run_job(env)
    assert run.result == code
    assert len(launch_calls(env)) == 1 and len(env.calls("agent-spawn", "resume")) == 1
    if outcome == "timeout":
        assert attention_of(env) == {"agent_failed": {"code": "timeout"}}


# --- the foreground run of start -----------------------------------------------------------------


@pytest.fixture
def fg(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    monkeypatch.setattr(prompt, "new_run_token", lambda: TOKEN)
    env = make_env(monkeypatch, fakes, tmp_path, extra="jobs:\n  enabled: false\n")
    env.prime()
    f = fakes
    f.respond("agent-spawn", "launch", sample="launch-dry-run/default", argv_has=("--dry-run",))
    f.respond("agent-spawn", "list", payload={"agents": []})
    return env


def start_fg(env: StartEnv, capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any]]:
    code, out = env.start(capsys, f"main:{KEY}", schema=False)
    return code, out


def test_a_start_without_jobs_runs_the_job_command_in_its_own_process(
    fg: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    fg.fakes.respond(
        "agent-spawn", "launch", payload=agent_result(artifact=write_artifact(fg.tmp_path))
    )
    code, out = start_fg(fg, capsys)
    assert code == 0 and out["job"] == {"id": None, "foreground": True, "exit_code": 0}
    item = row(fg)
    marker = json.loads(item["job"])
    assert marker["foreground"] is True and marker["pid"] == os.getpid()
    assert json.loads(item["last_artifact"])["branch"]
    assert fg.calls("jobsctl", "add") == [] and fg.calls("jobsctl", "show") == []
    assert os.listdir(fg.state_dir / "prompts") == []


@pytest.mark.parametrize("exit_code", [14, 16, 17, 18])
def test_a_foreground_start_exits_with_the_jobs_exit_code(
    fg: StartEnv, capsys: pytest.CaptureFixture[str], exit_code: int
) -> None:
    outcome = {14: "exited-unreported", 16: "timeout", 17: "lost", 18: "failed"}[exit_code]
    fg.fakes.respond(
        "agent-spawn",
        "launch",
        payload=agent_result(outcome, exit_code, report_status=None),
        code=exit_code,
        validate=False,
    )
    code, out = start_fg(fg, capsys)
    assert code == exit_code and out["job"]["exit_code"] == exit_code
    assert json.loads(row(fg)["agent"])["id"] == AGENT


def test_a_foreground_failure_carries_its_envelope(
    fg: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    fg.fakes.fail_error("agent-spawn", 12, "lower_failed", command="launch", validate=False)
    code, out = start_fg(fg, capsys)
    assert code == 12 and out["error"]["code"] == "lower_failed"
    # the job command restored the start (the claim is released, the item failed)
    assert row(fg)["phase"] == "failed"


def test_a_foreground_job_refuses_without_the_marker(
    fg: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    """The in-process runner is the only current job of a foreground item: a second `_job`
    process (another pid) is refused."""
    fg.fakes.respond(
        "agent-spawn", "launch", payload=agent_result(artifact=write_artifact(fg.tmp_path))
    )
    assert start_fg(fg, capsys)[0] == 0
    fg.fakes.reset_rules()
    marker = {**json.loads(row(fg)["job"]), "pid": os.getpid() + 1}  # another process's marker
    with sqlite3.connect(fg.state_dir / "state.db") as conn:
        conn.execute(
            "UPDATE work_items SET job = ? WHERE id = ?", (json.dumps(marker), row(fg)["id"])
        )
    run = run_job(fg, job_id=None)
    assert run.code == 20


def test_sigterm_in_a_foreground_start_stops_the_agent_and_leaves_the_marker(
    fg: StartEnv, children: list[subprocess.Popen[str]]
) -> None:
    fg.fakes.hang("agent-spawn", "launch")
    environ = {
        **isolated_env(fg.tmp_path),
        "PATH": str(fg.fakes.bin),
        "TICKET_WORK_INSTANCE": INSTANCE,
        "PYTHONPATH": str(Path(__file__).resolve().parent.parent / "src"),
        "TICKET_WORK_TEST_TOKEN": TOKEN,
    }
    code = (
        "import sys; from ticket_work import prompt; prompt.new_run_token = lambda: "
        f"{TOKEN!r}; from ticket_work.cli import main; sys.exit(main())"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", code, *fg.args("start", f"main:{KEY}")],
        env=environ,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    children.append(child)
    calls = wait_for(lambda: running_agent_calls(fg), "the agent call")
    pids = [(c.pid, c.start_time) for c in calls]
    child.send_signal(signal.SIGTERM)
    assert child.wait(timeout=60) == 143
    wait_gone(pids)
    item = row(fg)
    assert item["phase"] == "starting" and json.loads(item["job"])["foreground"] is True
    assert item["cleanup_claim"] == "held" and item["agent"] is None
    assert os.listdir(fg.state_dir / "prompts") == []


def test_the_flag_values_of_a_foreground_launch_are_the_same_as_a_queued_one(
    fg: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    fg.fakes.respond(
        "agent-spawn", "launch", payload=agent_result(artifact=write_artifact(fg.tmp_path))
    )
    assert start_fg(fg, capsys)[0] == 0
    argv = launch_calls(fg)[0].argv
    assert "--actor=human:t" in argv
    assert "--decision-id=start-by:human:t" in argv
