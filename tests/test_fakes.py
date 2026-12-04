"""The fake sibling binaries themselves: default answers, fault injection, the call log."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.fakebin import fakecore
from tests.fakes import FakeTools, error_body
from tests.helpers import isolated_env

# One representative argv per default answer: (tool, argv).
EVERY_COMMAND = [
    ("ticketctl", ["get", "K-1", "--json"]),
    ("ticketctl", ["whoami", "--json"]),
    ("ticketctl", ["--site", "s", "sites", "resolve", "K-1", "--json"]),
    ("ticketctl", ["transition", "K-1", "--to", "x", "--json"]),
    ("ticketctl", ["transitions", "K-1", "--json"]),
    ("ticketctl", ["sprint", "add", "K-1", "--json"]),
    ("ticketctl", ["sprint", "remove", "K-1", "--json"]),
    ("ticketctl", ["update", "K-1", "--json"]),
    ("ticketctl", ["comment", "K-1", "--json"]),
    ("ticket-queue", ["next", "--json"]),
    ("ticket-queue", ["next", "--claim", "--json"]),
    ("ticket-queue", ["claim", "K-1", "--json"]),
    ("ticket-queue", ["claims", "--json"]),
    ("ticket-queue", ["release", "K-1", "--json"]),
    ("forgectl", ["prs", "--json"]),
    ("forgectl", ["show", "x", "--json"]),
    ("forgectl", ["whoami", "--json"]),
    ("forgectl", ["snapshot", "x", "--json"]),
    ("agent-spawn", ["launch", "--json"]),
    ("agent-spawn", ["launch", "--dry-run", "--json"]),
    ("agent-spawn", ["resume", "ag-abcdefgh", "--json"]),
    ("agent-spawn", ["wait", "ag-abcdefgh", "--json"]),
    ("agent-spawn", ["list", "--json"]),
    ("agent-spawn", ["show", "ag-abcdefgh", "--json"]),
    ("agent-spawn", ["label", "add", "ag-abcdefgh", "a=b", "--json"]),
    ("agent-spawn", ["label", "remove", "ag-abcdefgh", "a=b", "--json"]),
    ("agent-spawn", ["teardown", "ag-abcdefgh", "--json"]),
    ("agent-spawn", ["teardown", "--dry-run", "ag-abcdefgh", "--json"]),
    ("jobsctl", ["add", "--json"]),
    ("jobsctl", ["show", "jb-abcdefgh", "--json"]),
    ("jobsctl", ["cancel", "jb-abcdefgh", "--json"]),
    ("jobsctl", ["retry", "jb-abcdefgh", "--json"]),
    ("jobsctl", ["resolve", "jb-abcdefgh", "--json"]),
    ("jobsctl", ["capacity", "--json"]),
    ("wtctl", ["locate", "x", "--json"]),
    ("wtctl", ["show", "x", "--json"]),
]


def call(
    fakes: FakeTools,
    tool: str,
    *argv: str,
    stdin: str = "",
    env: dict[str, str] | None = None,
    timeout: float = 30,
) -> subprocess.CompletedProcess[str]:
    child_env = {**isolated_env(fakes.bin.parent), "PATH": str(fakes.bin), **(env or {})}
    return subprocess.run(
        [fakes.path(tool), *argv],
        input=stdin,
        capture_output=True,
        text=True,
        env=child_env,
        timeout=timeout,
        check=False,
    )


@pytest.mark.parametrize(
    ("tool", "argv"), EVERY_COMMAND, ids=lambda v: " ".join(v) if isinstance(v, list) else v
)
def test_every_command_answers_with_a_schema_valid_default(
    fakes: FakeTools, tool: str, argv: list[str]
) -> None:
    done = call(fakes, tool, *argv)
    assert done.returncode == 0, done.stderr
    assert isinstance(json.loads(done.stdout), dict)
    assert fakes.violations() == []


def test_the_default_answers_cover_every_listed_command() -> None:
    covered = {(tool, fakecore.command_of(tool, argv)) for tool, argv in EVERY_COMMAND}
    listed = {(tool, cmd) for tool, cmds in fakecore.COMMANDS.items() for cmd in cmds}
    assert listed <= covered


def test_a_call_without_json_is_a_usage_error(tmp_path: Path) -> None:
    fakes = FakeTools(tmp_path / "f")
    done = call(fakes, "ticketctl", "get", "K-1")
    assert done.returncode == fakecore.EXIT_USAGE
    assert done.stdout == ""
    assert [c.violation for c in fakes.violations()] == ["no_json"]


def test_an_unknown_command_has_no_sample(tmp_path: Path) -> None:
    fakes = FakeTools(tmp_path / "f")
    done = call(fakes, "wtctl", "bogus", "--json")
    assert done.returncode == fakecore.EXIT_NO_SAMPLE
    assert [c.violation for c in fakes.calls()] == ["no_sample"]


def test_the_call_log_records_argv_stdin_and_pids(fakes: FakeTools) -> None:
    done = call(fakes, "ticketctl", "comment", "K-1", "--body-file", "-", "--json", stdin="hello é")
    (entry,) = fakes.calls()
    assert entry.argv == ("comment", "K-1", "--body-file", "-", "--json")
    assert entry.stdin == "hello é"
    assert entry.command == ("comment",)
    assert entry.exit == done.returncode == 0
    assert entry.pid > 0 and entry.ppid == os.getpid()


@pytest.mark.parametrize("code", [1, 2, 10, 11, 12, 13, 20, 21, 22, 130, 143, 255])
def test_an_injected_exit_code_is_the_exit_code(fakes: FakeTools, code: int) -> None:
    fakes.fail_exit("jobsctl", code, stderr="boom")
    done = call(fakes, "jobsctl", "capacity", "--json")
    assert (done.returncode, done.stdout, done.stderr) == (code, "", "boom")


def test_an_injected_error_envelope_fits_the_tool_schema(fakes: FakeTools) -> None:
    fakes.fail_error("ticketctl", 12, "rate_limited", "slow down", retryable=True, retry_after_s=3)
    done = call(fakes, "ticketctl", "get", "K-1", "--json")
    assert done.returncode == 12
    assert json.loads(done.stdout)["error"]["code"] == "rate_limited"
    assert "slow down" in done.stderr


@pytest.mark.parametrize(
    ("tool", "error_code"),
    [
        ("ticketctl", "not_found"),
        ("ticket-queue", "not_found"),
        ("forgectl", "not_found"),
        ("agent-spawn", "not_found"),
        ("jobsctl", "not_found"),
        ("wtctl", "not_found"),
    ],
)
def test_every_tool_can_inject_an_error_envelope(
    fakes: FakeTools, tool: str, error_code: str
) -> None:
    command = {"ticketctl": "get", "ticket-queue": "claims", "forgectl": "prs"}.get(tool, "show")
    fakes.fail_error(tool, 10, error_code, "gone")
    done = call(fakes, tool, command, "--json")
    assert done.returncode == 10
    assert json.loads(done.stdout) == {"error": error_body(tool, error_code, "gone")}


def test_an_envelope_that_breaks_the_schema_is_refused(tmp_path: Path) -> None:
    fakes = FakeTools(tmp_path / "f")
    fakes.fail_error("jobsctl", 10, "not_a_jobsctl_code")
    done = call(fakes, "jobsctl", "show", "x", "--json")
    assert done.returncode == fakecore.EXIT_VIOLATION
    assert done.stdout == ""
    assert [c.violation is not None for c in fakes.calls()] == [True]


def test_an_invalid_payload_can_be_injected_when_validation_is_off(fakes: FakeTools) -> None:
    fakes.respond("wtctl", "locate", payload={"hostile": "<b>"}, validate=False)
    done = call(fakes, "wtctl", "locate", "x", "--json")
    assert json.loads(done.stdout) == {"hostile": "<b>"}


def test_a_payload_is_validated_against_the_schema_of_its_command(tmp_path: Path) -> None:
    fakes = FakeTools(tmp_path / "f")
    fakes.respond("wtctl", "locate", payload={"hostile": "<b>"})
    done = call(fakes, "wtctl", "locate", "x", "--json")
    assert done.returncode == fakecore.EXIT_VIOLATION


def test_a_named_sample_and_an_exit_code_can_be_injected(fakes: FakeTools) -> None:
    fakes.respond("ticket-queue", "next", sample="next/empty", code=22)
    done = call(fakes, "ticket-queue", "next", "--json")
    assert done.returncode == 22
    assert json.loads(done.stdout) == fakecore.load_sample("ticket-queue", "next", "empty")


def test_nth_and_argv_filters_pick_the_call(fakes: FakeTools) -> None:
    fakes.fail_exit("ticketctl", 12, "get", nth=2)
    fakes.fail_exit("ticketctl", 20, "get", argv_has=("K-9",))
    codes = [
        call(fakes, "ticketctl", "get", key, "--json").returncode
        for key in ("K-1", "K-2", "K-3", "K-9")
    ]
    assert codes == [0, 12, 0, 20]


def test_a_hanging_fake_logs_its_pid_and_can_be_stopped(fakes: FakeTools) -> None:
    fakes.hang("forgectl", "prs")
    child = subprocess.Popen(
        [fakes.path("forgectl"), "prs", "--json"],
        env={**isolated_env(fakes.bin.parent), "PATH": str(fakes.bin)},
    )
    try:
        deadline = time.monotonic() + 10
        while not fakes.calls() and time.monotonic() < deadline:
            time.sleep(0.05)
        (entry,) = fakes.calls()
        assert entry.pid == child.pid
        assert entry.exit is None
        assert child.poll() is None
    finally:
        child.send_signal(signal.SIGKILL)
        child.wait()


def _crash_caller(fakes: FakeTools, env: dict[str, str]) -> subprocess.Popen[str]:
    """A throwaway process that calls the fakes: the one a crash is allowed to kill."""
    code = (
        "import subprocess, sys\n"
        f"for key in ('K-1', 'K-2', 'K-3'):\n"
        f"    subprocess.run([{fakes.path('ticketctl')!r}, 'get', key, '--json'], check=False)\n"
        "print('finished')\n"
    )
    return subprocess.Popen(
        [sys.executable, "-c", code],
        env={**isolated_env(fakes.bin.parent), "PATH": str(fakes.bin), **env},
        stdout=subprocess.PIPE,
        text=True,
    )


@pytest.mark.parametrize(("when", "calls_logged"), [("after", 2), ("before", 2)])
def test_a_crash_kills_the_armed_caller_between_two_calls(
    fakes: FakeTools, when: str, calls_logged: int
) -> None:
    fakes.crash(when, "ticketctl", "get", nth=2)
    caller = _crash_caller(fakes, fakes.child_env())
    out, _ = caller.communicate(timeout=30)
    assert caller.returncode == -signal.SIGKILL
    assert "finished" not in out
    calls = fakes.calls()
    assert len(calls) == calls_logged
    assert all(c.ppid == caller.pid for c in calls)
    # "after" answered before the kill; "before" never did.
    assert (calls[-1].exit is None) == (when == "before")


def test_a_crash_without_the_armed_token_kills_nobody(fakes: FakeTools) -> None:
    fakes.crash("after", "ticketctl", "get", nth=1)
    done = call(fakes, "ticketctl", "get", "K-1", "--json")
    assert done.returncode == fakecore.EXIT_NOT_ARMED
    assert "no armed token" in done.stderr


def test_a_crash_with_a_wrong_token_kills_nobody(fakes: FakeTools) -> None:
    fakes.crash("before", "ticketctl", "get", nth=1)
    done = call(fakes, "ticketctl", "get", "K-1", "--json", env={fakecore.CRASH_TOKEN_ENV: "wrong"})
    assert done.returncode == fakecore.EXIT_NOT_ARMED


def test_the_fakes_are_isolated_wrapper_scripts(fakes: FakeTools) -> None:
    for tool in fakecore.COMMANDS:
        text = Path(fakes.path(tool)).read_text(encoding="utf-8")
        assert text.startswith(f"#!{sys.executable}\n")
        assert os.access(fakes.path(tool), os.X_OK)
