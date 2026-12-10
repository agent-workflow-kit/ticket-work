"""The fake sibling binaries themselves: default answers, fault injection, the call log."""

from __future__ import annotations

import json
import os
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.fakebin import fakecore, tables
from tests.fakes import FakeTools, error_body
from tests.helpers import isolated_env

# One representative argv per default answer: (tool, argv).
EVERY_COMMAND = [
    ("ticketctl", ["get", "K-1", "--json"]),
    ("ticketctl", ["whoami", "--json"]),
    ("ticketctl", ["--site", "s", "sites", "resolve", "K-1", "--json"]),
    ("ticketctl", ["sites", "resolve", "--project", "PROJ", "--json"]),
    ("ticketctl", ["sprints", "resolve", "open", "--site", "s", "--project", "PROJ", "--json"]),
    ("ticketctl", ["transition", "K-1", "--to", "x", "--json"]),
    ("ticketctl", ["transition", "K-1", "--to", "x", "--dry-run", "--json"]),
    ("ticketctl", ["transitions", "K-1", "--json"]),
    ("ticketctl", ["sprint", "add", "K-1", "--sprint", "open", "--json"]),
    ("ticketctl", ["sprint", "add", "K-1", "--sprint", "open", "--dry-run", "--json"]),
    ("ticketctl", ["sprint", "remove", "K-1", "--json"]),
    ("ticketctl", ["sprint", "remove", "K-1", "--dry-run", "--json"]),
    ("ticketctl", ["update", "K-1", "--title", "t", "--json"]),
    ("ticketctl", ["update", "K-1", "--title", "t", "--dry-run", "--json"]),
    ("ticketctl", ["comment", "K-1", "--body", "b", "--json"]),
    ("ticketctl", ["comment", "K-1", "--body", "b", "--dry-run", "--json"]),
    ("ticket-queue", ["next", "--json"]),
    ("ticket-queue", ["next", "--claim", "--json"]),
    ("ticket-queue", ["next", "--claim", "--dry-run", "--json"]),
    ("ticket-queue", ["claim", "K-1", "--json"]),
    ("ticket-queue", ["claim", "K-1", "--dry-run", "--json"]),
    ("ticket-queue", ["claims", "--json"]),
    ("ticket-queue", ["release", "K-1", "--json"]),
    ("ticket-queue", ["release", "K-1", "--dry-run", "--json"]),
    ("ticket-queue", ["validate", "--json"]),
    ("forgectl", ["prs", "--author", "me", "--json"]),
    ("forgectl", ["show", "x", "--json"]),
    ("forgectl", ["whoami", "--json"]),
    ("forgectl", ["snapshot", "x", "--json"]),
    ("agent-spawn", ["launch", "--json"]),
    ("agent-spawn", ["launch", "--dry-run", "--json"]),
    ("agent-spawn", ["resume", "ag-abcdefgh", "--json"]),
    ("agent-spawn", ["resume", "ag-abcdefgh", "--dry-run", "--json"]),
    ("agent-spawn", ["wait", "ag-abcdefgh", "--json"]),
    ("agent-spawn", ["list", "--json"]),
    ("agent-spawn", ["show", "ag-abcdefgh", "--json"]),
    ("agent-spawn", ["label", "add", "ag-abcdefgh", "a=b", "--json"]),
    ("agent-spawn", ["label", "add", "ag-abcdefgh", "a=b", "--dry-run", "--json"]),
    ("agent-spawn", ["label", "remove", "ag-abcdefgh", "a=b", "--json"]),
    ("agent-spawn", ["label", "remove", "ag-abcdefgh", "a=b", "--dry-run", "--json"]),
    ("agent-spawn", ["teardown", "ag-abcdefgh", "--json"]),
    ("agent-spawn", ["teardown", "--dry-run", "ag-abcdefgh", "--json"]),
    ("jobsctl", ["add", "--json", "--", "echo", "hi"]),
    ("jobsctl", ["add", "--dry-run", "--json", "--", "echo", "hi"]),
    ("jobsctl", ["show", "jb-abcdefgh", "--json"]),
    ("jobsctl", ["cancel", "jb-abcdefgh", "--json"]),
    ("jobsctl", ["retry", "jb-abcdefgh", "--json"]),
    ("jobsctl", ["resolve", "jb-abcdefgh", "--json"]),
    ("jobsctl", ["capacity", "--json"]),
    ("wtctl", ["locate", "x", "--json"]),
    ("wtctl", ["show", "x", "--json"]),
]


# One valid read call per tool.
READ_ARGS = {
    "ticketctl": ["get", "K-1"],
    "ticket-queue": ["claims"],
    "forgectl": ["prs", "--author", "me"],
    "agent-spawn": ["show", "ag-abcdefgh"],
    "jobsctl": ["show", "jb-abcdefgh"],
    "wtctl": ["show", "x"],
}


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


def test_an_unknown_command_is_a_usage_error_and_a_violation(tmp_path: Path) -> None:
    fakes = FakeTools(tmp_path / "f")
    done = call(fakes, "wtctl", "bogus", "--json")
    assert done.returncode == fakecore.EXIT_USAGE
    assert [c.violation for c in fakes.calls()] == ["unknown_command"]


def test_agent_spawn_list_accepts_the_torn_down_status(fakes: FakeTools) -> None:
    done = call(fakes, "agent-spawn", "list", "--status", "torn_down", "--json")
    assert done.returncode == 0 and fakes.violations() == []


@pytest.mark.parametrize("status", ["torn-down", "gone"])
def test_agent_spawn_list_refuses_a_value_that_is_not_an_agent_status(
    tmp_path: Path, status: str
) -> None:
    fakes = FakeTools(tmp_path / "f")
    done = call(fakes, "agent-spawn", "list", "--status", status, "--json")
    assert done.returncode == fakecore.EXIT_USAGE
    assert [c.violation for c in fakes.violations()] == ["usage"]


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
    fakes.fail_error(tool, 10, error_code, "gone")
    done = call(fakes, tool, *READ_ARGS[tool], "--json")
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
        [fakes.path("forgectl"), "prs", "--author", "me", "--json"],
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


# --- review round 1: fidelity -----------------------------------------------------------------


def _json(done: subprocess.CompletedProcess[str]) -> dict[str, object]:
    assert done.stdout, done.stderr
    return json.loads(done.stdout)


@pytest.mark.parametrize(
    ("tool", "argv", "expected"),
    [
        ("ticketctl", ["transition", "K-1", "--to", "x"], {"action": "transition"}),
        ("ticketctl", ["comment", "K-1", "--body", "b"], {"action": "comment"}),
        ("ticketctl", ["update", "K-1", "--title", "t"], {"action": "update"}),
        ("ticketctl", ["sprint", "add", "K-1", "--sprint", "1"], {"action": "sprint_add"}),
        ("ticketctl", ["sprint", "remove", "K-1"], {"action": "sprint_remove"}),
        ("ticket-queue", ["claim", "K-1"], {"dry_run": True}),
        ("ticket-queue", ["release", "K-1"], {"dry_run": True}),
        ("ticket-queue", ["next", "--claim"], {"dry_run": True}),
        ("jobsctl", ["add", "--", "echo", "hi"], {"dry_run": True, "job": None}),
        ("jobsctl", ["cancel", "jb-abcdefgh"], {"dry_run": True}),
        ("agent-spawn", ["label", "add", "ag-abcdefgh", "a=b"], {"dry_run": True}),
        ("agent-spawn", ["label", "remove", "ag-abcdefgh", "a=b"], {"dry_run": True}),
        ("agent-spawn", ["resume", "ag-abcdefgh"], {"dry_run": True, "resume": True}),
        ("agent-spawn", ["launch"], {"dry_run": True, "resume": False}),
        ("agent-spawn", ["teardown", "ag-abcdefgh"], {"dry_run": True, "would_refuse": None}),
    ],
)
def test_dry_run_answers_with_the_plan_or_dry_run_shape(
    fakes: FakeTools, tool: str, argv: list[str], expected: dict[str, object]
) -> None:
    split = argv.index("--") if "--" in argv else len(argv)
    done = call(fakes, tool, *argv[:split], "--dry-run", "--json", *argv[split:])
    assert done.returncode == 0, done.stderr
    out = _json(done)
    assert {k: out.get(k) for k in expected} == expected
    assert fakes.violations() == []


def test_a_dry_run_after_the_dashes_is_not_the_flag(fakes: FakeTools) -> None:
    done = call(fakes, "jobsctl", "add", "--json", "--", "echo", "--dry-run")
    out = _json(done)
    assert out["dry_run"] is False and out["job"] is not None


def test_a_teardown_dry_run_refusal_is_exit_20_with_a_reason(tmp_path: Path) -> None:
    fakes = FakeTools(tmp_path / "f")
    fakes.respond("agent-spawn", "teardown", sample="teardown-dry-run/refused", code=20)
    done = call(fakes, "agent-spawn", "teardown", "--dry-run", "ag-abcdefgh", "--json")
    assert done.returncode == 20
    assert _json(done)["would_refuse"]
    assert fakes.violations() == []
    # The same refusal with exit 0 does not fit.
    other = FakeTools(tmp_path / "g")
    other.respond("agent-spawn", "teardown", sample="teardown-dry-run/refused", code=0)
    assert call(other, "agent-spawn", "teardown", "ag-abcdefgh", "--json").returncode == 97


@pytest.mark.parametrize("command", ["launch", "resume", "wait"])
def test_result_file_receives_exactly_the_printed_json(
    fakes: FakeTools, tmp_path: Path, command: str
) -> None:
    target = tmp_path / "out" / "result.json"
    target.parent.mkdir()
    argv = [command, "ag-abcdefgh"] if command != "launch" else [command]
    done = call(fakes, "agent-spawn", *argv, "--result-file", str(target), "--json")
    assert done.returncode == 0, done.stderr
    assert target.read_text(encoding="utf-8") == done.stdout
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert [p.name for p in target.parent.iterdir()] == ["result.json"]


def test_result_file_also_receives_an_error_envelope_and_a_usage_error(tmp_path: Path) -> None:
    fakes = FakeTools(tmp_path / "f")
    target = tmp_path / "r.json"
    fakes.fail_error("agent-spawn", 12, "launch_failed", "boom", command="launch")
    done = call(fakes, "agent-spawn", "launch", "--result-file", str(target), "--json")
    assert done.returncode == 12
    assert target.read_text(encoding="utf-8") == done.stdout
    assert json.loads(done.stdout)["error"]["code"] == "launch_failed"
    again = tmp_path / "again.json"
    done = call(fakes, "agent-spawn", "wait", "--result-file", str(again), "--json")  # no id
    assert done.returncode == fakecore.EXIT_USAGE
    assert again.read_text(encoding="utf-8") == done.stdout != ""


@pytest.mark.parametrize(
    ("tool", "error_code", "exit_code", "command"),
    [
        ("ticketctl", "partial", 10, "get"),  # get exit 10 with code partial
        ("ticketctl", "not_found", 12, "get"),
        ("forgectl", "partial_results", 12, "prs"),  # partial_results is never an envelope
        ("forgectl", "refused", 20, "show"),  # a refusal without a reason
        ("ticketctl", "stale_ticket", 20, "get"),  # reason required (null by default)
        ("ticket-queue", "refused", 20, "claims"),
        ("jobsctl", "refused", 20, "capacity"),
        ("wtctl", "refused", 20, "show"),
        ("agent-spawn", "refused", 20, "show"),
        ("agent-spawn", "failed", 10, "show"),
    ],
)
def test_an_impossible_error_exit_combination_is_a_violation(
    tmp_path: Path, tool: str, error_code: str, exit_code: int, command: str
) -> None:
    fakes = FakeTools(tmp_path / "f")
    fakes.fail_error(tool, exit_code, error_code, "m")
    done = call(fakes, tool, *READ_ARGS[tool], "--json")
    assert done.returncode == fakecore.EXIT_VIOLATION
    assert done.stdout == ""
    assert len(fakes.violations()) == 1


@pytest.mark.parametrize(
    ("tool", "command", "sample", "code"),
    [
        ("ticket-queue", "next", "next/empty", 0),  # queue next empty with exit 0
        ("ticket-queue", "next", "next/default", 22),
        ("agent-spawn", "wait", "wait/done", 15),  # wait done with exit 15
        ("agent-spawn", "wait", "wait/done", 13),
        ("ticketctl", "get", "get/single", 12),
        ("ticket-queue", "validate", "validate/failed", 0),
        ("ticket-queue", "validate", "validate/default", 12),
    ],
)
def test_an_output_with_the_wrong_exit_code_is_a_violation(
    tmp_path: Path, tool: str, command: str, sample: str, code: int
) -> None:
    fakes = FakeTools(tmp_path / "f")
    fakes.respond(tool, command, sample=sample, code=code)
    args = {"wait": ["wait", "ag-abcdefgh"], "next": ["next"], "validate": ["validate"]}.get(
        command, READ_ARGS[tool]
    )
    done = call(fakes, tool, *args, "--json")
    assert done.returncode == fakecore.EXIT_VIOLATION
    assert len(fakes.violations()) == 1


@pytest.mark.parametrize(
    ("tool", "command", "sample", "code", "args"),
    [
        ("ticket-queue", "next", "next/empty", 22, ["next"]),
        ("ticket-queue", "validate", "validate/failed", 12, ["validate"]),
        ("agent-spawn", "wait", "wait/done", 0, ["wait", "ag-abcdefgh"]),
    ],
)
def test_the_documented_combinations_are_accepted(
    fakes: FakeTools, tool: str, command: str, sample: str, code: int, args: list[str]
) -> None:
    fakes.respond(tool, command, sample=sample, code=code)
    assert call(fakes, tool, *args, "--json").returncode == code


def test_every_tabled_error_code_is_in_the_pinned_error_schema() -> None:
    """The tables are not wishful: each tabled error code is one the sibling's own error schema
    accepts (details and reason depend on the code and are not judged here)."""
    for tool, codes in tables.ERROR_EXITS.items():
        validator = fakecore.validator_for(tool, "error")
        for error_code in codes:
            envelope = {"error": {"code": error_code, "message": "m"}}
            at_code = [e for e in validator.iter_errors(envelope) if "code" in e.absolute_path]
            assert at_code == [], (tool, error_code)


@pytest.mark.parametrize(
    ("tool", "argv"),
    [
        ("ticketctl", ["transition", "K-1", "--to", "x", "--yes"]),  # --yes without --expect-plan
        ("ticketctl", ["comment", "K-1", "--body", "b", "--yes", "--expect-plan", "h"]),  # no key
        ("ticketctl", ["transition", "K-1"]),  # neither --to nor --transition-id
        ("ticketctl", ["transition", "K-1", "--to", "x", "--transition-id", "3"]),
        ("ticketctl", ["sprint", "add", "K-1"]),  # no --sprint
        ("ticketctl", ["sprint", "remove", "K-1", "--sprint", "1"]),  # remove takes no --sprint
        ("ticketctl", ["update", "K-1"]),  # no change flag
        ("ticketctl", ["comment", "K-1"]),  # no body
        ("ticketctl", ["get", "K-1", "--dry-run"]),  # a write flag on a read
        ("ticketctl", ["get", "K-1", "--bogus"]),  # an unknown flag
        ("ticketctl", ["get"]),  # no key
        ("ticket-queue", ["next", "--holder", "h"]),  # --holder without --claim
        ("ticket-queue", ["next", "--dry-run"]),
        ("forgectl", ["prs"]),  # neither --repo nor --author
        ("forgectl", ["prs", "--repo", "r", "--host", "h"]),
        ("forgectl", ["show", "x", "--no-bodies"]),  # snapshot's flag only
        ("jobsctl", ["add"]),  # nothing after --
        ("jobsctl", ["add", "--"]),
        ("agent-spawn", ["label", "add", "ag-abcdefgh"]),  # no pair
        ("agent-spawn", ["label", "add", "ag-abcdefgh", "nopair"]),
        ("agent-spawn", ["label", "add", "--session", "cs-1"]),  # no pair
        ("agent-spawn", ["label", "add", "--session", "cs-1", "nopair"]),
        ("agent-spawn", ["label", "add", "ag-abcdefgh", "--session", "cs-1", "a=b"]),  # both
        ("agent-spawn", ["label", "remove", "--session", "cs-1", "a=b"]),  # add only
        ("jobsctl", ["show"]),  # neither an id nor --unique-key
        ("jobsctl", ["show", "jb-abcdefgh", "--unique-key", "k"]),  # both
        ("agent-spawn", ["show", "ag-abcdefgh", "--dry-run"]),
        ("wtctl", ["locate"]),  # no repo id
        ("wtctl", ["locate", "x", "--dry-run"]),  # locate takes no --dry-run
        ("wtctl", ["show", "x", "--bogus"]),
        # agent-spawn launch and resume: Launch flags and Resume order step 1
        ("agent-spawn", ["launch", "--bogus"]),
        ("agent-spawn", ["launch", "--mode", "root"]),
        ("agent-spawn", ["launch", "--sandbox", "none"]),
        ("agent-spawn", ["launch", "--setting-sources", "user,nope"]),
        ("agent-spawn", ["launch", "--timeout", "0"]),
        ("agent-spawn", ["launch", "--timeout", "soon"]),
        ("agent-spawn", ["launch", "--model", "-m"]),
        ("agent-spawn", ["launch", "--env-allowlist-only", "A=B"]),
        ("agent-spawn", ["launch", "--label", "agent=x"]),
        ("agent-spawn", ["launch", "--label", "nopair"]),
        ("agent-spawn", ["launch", "--worktree", "new"]),  # no --repo
        ("agent-spawn", ["launch", "--worktree", "relative/dir", "--repo", "r"]),
        ("agent-spawn", ["launch", "--branch", "b"]),  # no --worktree new
        ("agent-spawn", ["launch", "--worktree", "none", "--base", "main"]),
        ("agent-spawn", ["launch", "--prompt", "t", "--prompt-file", "/p"]),
        ("agent-spawn", ["launch", "ag-abcdefgh"]),  # a positional
        ("agent-spawn", ["resume"]),  # neither an id nor --select
        ("agent-spawn", ["resume", "ag-abcdefgh", "--repo", "r"]),
        ("agent-spawn", ["resume", "ag-abcdefgh", "--worktree", "new"]),
        ("agent-spawn", ["resume", "ag-abcdefgh", "--branch", "b"]),
        ("agent-spawn", ["resume", "ag-abcdefgh", "--base", "main"]),
        ("agent-spawn", ["resume", "ag-abcdefgh", "--ephemeral"]),
        ("agent-spawn", ["resume", "ag-abcdefgh", "--hook", "pre-launch=true"]),
        ("agent-spawn", ["resume", "ag-abcdefgh", "--prompt", "t", "--prompt-file", "/p"]),
        ("agent-spawn", ["resume", "ag-abcdefgh", "--cwd", "/x"]),  # --cwd needs --fork
        ("agent-spawn", ["resume", "ag-abcdefgh", "--select", "a=b"]),  # both forms
    ],
)
def test_an_argv_the_sibling_would_refuse_exits_2_and_is_a_violation(
    tmp_path: Path, tool: str, argv: list[str]
) -> None:
    fakes = FakeTools(tmp_path / "f")
    done = call(fakes, tool, "--json", *argv)
    assert done.returncode == fakecore.EXIT_USAGE, done.stderr
    assert [c.violation for c in fakes.calls()] == ["usage"]
    if done.stdout:
        assert json.loads(done.stdout)["error"]["code"] in ("usage", "invalid_argument")


@pytest.mark.parametrize(
    ("tool", "argv"),
    [
        ("ticketctl", ["transition", "K-1", "--to", "x", "--yes", "--expect-plan", "h"]),
        ("ticketctl", ["transition", "K-1", "--to", "x", "--yes", "--dry-run"]),
        ("ticketctl", ["--site", "s", "comment", "K-1", "--body-file", "-", "--dedupe-key", "k"]),
        (
            "ticketctl",
            ["comment", "K-1", "--body", "b", "--yes", "--expect-plan", "h", "--dedupe-key", "k"],
        ),
        ("ticketctl", ["--timeout", "5s", "get", "K-1", "--fields", "title"]),
        ("ticket-queue", ["next", "--claim", "--holder", "h", "--ttl", "1h"]),
        ("forgectl", ["prs", "--query", "authored"]),
        ("forgectl", ["snapshot", "x", "--no-bodies"]),
        ("jobsctl", ["add", "--queue", "q", "--", "echo", "--bogus"]),
        ("agent-spawn", ["launch", "--repo", "r", "--worktree", "new"]),
        (
            "agent-spawn",
            [
                *("launch", "--kind", "implement", "--mode", "headless", "--repo", "r"),
                *("--worktree", "new", "--branch", "b", "--base", "main", "--sandbox", "off"),
                *("--setting-sources", "", "--timeout", "90m", "--env-allowlist-only", "PATH"),
                *("--label", "a=b", "--wait", "--actor=human:t"),
            ],
        ),
        (
            "agent-spawn",
            [
                *("resume", "ag-abcdefgh", "--mode", "interactive", "--skill", "s"),
                *("--setting-sources", "project,user", "--timeout", "none"),
                *("--prompt-file", "/p", "--wait", "--hook", "post-launch=true"),
            ],
        ),
        ("agent-spawn", ["resume", "--select", "a=b", "--select", "c=d"]),
        ("agent-spawn", ["resume", "ag-abcdefgh", "--fork", "--cwd", "/x"]),
        ("wtctl", ["locate", "x"]),
        ("jobsctl", ["show", "--unique-key", "k"]),
        ("jobsctl", ["show", "jb-abcdefgh", "--no-output"]),
        ("jobsctl", ["show", "--unique-key", "k", "--attempt", "1", "--no-output"]),
        ("agent-spawn", ["label", "add", "--session", "cs-1", "pr=1"]),
        ("agent-spawn", ["label", "add", "--session", "cs-1", "pr=1", "a=b"]),
    ],
)
def test_a_valid_argv_is_accepted(fakes: FakeTools, tool: str, argv: list[str]) -> None:
    done = call(fakes, tool, "--json", *argv)
    assert done.returncode == 0, done.stderr


def test_the_grammar_and_the_default_answers_cover_the_same_commands() -> None:
    for tool, commands in fakecore.COMMANDS.items():
        assert set(tables.GRAMMAR[tool]) == set(commands), tool


# --- arguments that select what the sample shows ---------------------------------------------


def test_get_comments_and_fields_select_what_is_printed(fakes: FakeTools) -> None:
    done = call(fakes, "ticketctl", "get", "K-1", "--comments", "2", "--json")
    (ticket,) = _json(done)["tickets"]  # type: ignore[misc]
    assert len(ticket["comments"]["items"]) == 2
    assert ticket["comments"]["truncated"] is True
    done = call(fakes, "ticketctl", "get", "K-1", "--fields", "title,status", "--json")
    (ticket,) = _json(done)["tickets"]  # type: ignore[misc]
    assert set(ticket) == {"key", "site", "title", "status"}


def test_snapshot_no_bodies_whoami_host_and_prs_filters(fakes: FakeTools) -> None:
    with_bodies = _json(call(fakes, "forgectl", "snapshot", "x", "--json"))
    without = _json(call(fakes, "forgectl", "snapshot", "x", "--no-bodies", "--json"))
    assert "body" in json.dumps(with_bodies["reviews"])
    assert "body" not in json.dumps(without["reviews"])
    assert without["body"] == with_bodies["body"]  # the PR's own body stays
    whoami = _json(call(fakes, "forgectl", "whoami", "--host", "github.com", "--json"))
    assert [h["host"] for h in whoami["hosts"]] == ["github.com"]  # type: ignore[index]
    base = ["prs", "--author", "me"]
    assert len(_json(call(fakes, "forgectl", *base, "--limit", "1", "--json"))["items"]) == 1  # type: ignore[arg-type]
    merged = _json(call(fakes, "forgectl", *base, "--state", "merged", "--json"))
    assert merged["items"] == []
    other = _json(call(fakes, "forgectl", "prs", "--author", "nobody", "--json"))
    assert other["items"] == []


# --- --version, --help and ticket-queue validate ----------------------------------------------


@pytest.mark.parametrize("flag", ["--version", "--help", "-h"])
@pytest.mark.parametrize("tool", sorted(fakecore.COMMANDS))
def test_version_and_help_print_plain_text_without_json(
    tmp_path: Path, tool: str, flag: str
) -> None:
    fakes = FakeTools(tmp_path / "f")
    done = call(fakes, tool, flag)
    pin = (fakecore.SCHEMAS / tool / "PIN").read_text(encoding="utf-8").split()[0]
    assert (done.returncode, done.stdout) == (0, f"{tool} {pin.removeprefix('v')}\n")
    assert fakes.calls() == []


def test_ticket_queue_validate_answers_the_pinned_schema(fakes: FakeTools) -> None:
    out = _json(call(fakes, "ticket-queue", "validate", "--probe", "--json"))
    assert out["ok"] is True


# --- the crash gate ----------------------------------------------------------------------------


def test_a_crash_only_kills_the_process_it_saw_at_its_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    control = tmp_path
    (control / "crash_token").write_text("tok", encoding="utf-8")
    monkeypatch.setenv(fakecore.CRASH_TOKEN_ENV, "tok")
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(fakecore.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    parent = os.getppid()
    start = fakecore._start_time(parent)  # pyright: ignore[reportPrivateUsage]
    for seen in [(parent + 1, start), (parent, "0"), (parent, None)]:  # other pid, other start
        with pytest.raises(SystemExit) as exit_info:
            fakecore._kill_caller(control, seen)  # pyright: ignore[reportPrivateUsage]
        assert exit_info.value.code == fakecore.EXIT_NOT_ARMED
    # The right process, but it does not carry the token itself: not killed either.
    with pytest.raises(SystemExit):
        fakecore._kill_caller(control, (parent, start))  # pyright: ignore[reportPrivateUsage]
    assert killed == []
    # With the token in its environment the same check goes through to the kill.
    monkeypatch.setattr(fakecore, "_carries_token", lambda pid, token: True)
    fakecore._kill_caller(control, (parent, start))  # pyright: ignore[reportPrivateUsage]
    assert killed == [(parent, signal.SIGKILL)]
