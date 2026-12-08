"""The gateway against the fake sibling binaries."""

from __future__ import annotations

import errno
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from tests.fakebin import fakecore, tables
from tests.fakes import FakeTools
from tests.helpers import isolated_env, validate_against
from tests.test_fakes import EVERY_COMMAND
from ticket_work import gateway
from ticket_work.audit import Attempt
from ticket_work.config import static_defaults
from ticket_work.gateway import (
    Gateway,
    GatewayError,
    GatewayTimeout,
    LowerFailure,
    LowerResult,
    command_of,
    is_write,
    parse_call_timeout,
)

READ_ARGS = {
    "ticketctl": ["get", "K-1"],
    "ticket-queue": ["claims"],
    "forgectl": ["prs", "--author", "me"],
    "agent-spawn": ["show", "ag-abcdefgh"],
    "jobsctl": ["show", "jb-abcdefgh"],
    "wtctl": ["show", "x"],
}


def make_gateway(fakes: FakeTools, **kwargs: Any) -> Gateway:
    env = {**isolated_env(fakes.bin.parent), "PATH": str(fakes.bin)}
    return Gateway(env=env, **kwargs)


def begin(tmp_path: Path) -> Attempt:
    return Attempt.begin(
        tmp_path / "state",
        actor="auto:test",
        decision_id=[],
        target="s:K-1",
        action="comment",
        inputs={},
    )


def assert_envelope_valid(failure: LowerFailure) -> None:
    assert failure.exit_code == 12
    validate_against("cli/error.json", failure.envelope())


# --- every sibling through the gateway -------------------------------------------------------


@pytest.mark.parametrize(
    ("tool", "argv"), EVERY_COMMAND, ids=lambda v: " ".join(v) if isinstance(v, list) else v
)
def test_every_fake_command_goes_through_the_gateway(
    fakes: FakeTools, tmp_path: Path, tool: str, argv: list[str]
) -> None:
    attempt = begin(tmp_path) if is_write(tool, argv) else None
    result = make_gateway(fakes).call(tool, argv, attempt=attempt)
    assert result.exit_code == 0
    assert result.tool == tool
    assert isinstance(result.require_object(), dict)
    (entry,) = fakes.calls()
    assert entry.argv == tuple(argv)


# --- reads and writes ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tool", "args", "expected"),
    [
        ("ticketctl", ["get", "K-1"], ("get",)),
        ("ticketctl", ["--site", "transition", "get", "K-1"], ("get",)),
        ("ticketctl", ["sprint", "add", "K-1"], ("sprint", "add")),
        ("ticketctl", ["--json", "sites", "resolve", "K-1"], ("sites", "resolve")),
        ("agent-spawn", ["--actor", "auto:x", "label", "add", "ag-1", "a=b"], ("label", "add")),
        ("ticket-queue", ["--config", "/x", "--decision-id", "d", "claim", "K-1"], ("claim",)),
        ("jobsctl", ["--json"], ()),
        ("jobsctl", ["--", "show"], ()),
    ],
)
def test_command_words(tool: str, args: list[str], expected: tuple[str, ...]) -> None:
    assert command_of(tool, args) == expected


@pytest.mark.parametrize(
    ("tool", "args", "writes"),
    [
        ("ticketctl", ["get", "K-1"], False),
        ("ticketctl", ["transitions", "K-1"], False),
        ("ticketctl", ["sites", "resolve", "K-1"], False),
        ("ticketctl", ["transition", "K-1"], True),
        ("ticketctl", ["transition", "K-1", "--dry-run"], False),
        ("ticketctl", ["sprint", "add", "K-1"], True),
        ("ticketctl", ["sprint", "remove", "K-1"], True),
        ("ticketctl", ["update", "K-1"], True),
        ("ticketctl", ["comment", "K-1"], True),
        ("ticketctl", ["comments", "K-1"], False),
        ("ticketctl", ["--site", "get", "update", "K-1"], True),
        ("ticket-queue", ["next"], False),
        ("ticket-queue", ["next", "--claim"], True),
        ("ticket-queue", ["next", "--claim", "--dry-run"], False),
        ("ticket-queue", ["claim", "K-1"], True),
        ("ticket-queue", ["claims"], False),
        ("ticket-queue", ["release", "K-1"], True),
        ("forgectl", ["prs"], False),
        ("forgectl", ["show", "x"], False),
        ("forgectl", ["merge", "x"], True),
        ("agent-spawn", ["launch"], True),
        ("agent-spawn", ["launch", "--dry-run"], False),
        ("agent-spawn", ["resume", "ag-1"], True),
        ("agent-spawn", ["wait", "ag-1"], False),
        ("agent-spawn", ["label", "add", "ag-1", "a=b"], True),
        ("agent-spawn", ["teardown", "ag-1"], True),
        ("jobsctl", ["add"], True),
        ("jobsctl", ["show", "jb-1"], False),
        ("jobsctl", ["cancel", "jb-1"], True),
        ("jobsctl", ["capacity"], False),
        # locate may auto-clone: a write, whatever flags it is given.
        ("wtctl", ["locate", "x"], True),
        ("wtctl", ["locate", "x", "--dry-run"], True),
        ("wtctl", ["show", "x"], False),
        # A command the table does not know counts as a write, and so does no command.
        ("wtctl", ["remove", "x"], True),
        ("wtctl", [], True),
    ],
)
def test_which_calls_write(tool: str, args: list[str], writes: bool) -> None:
    assert is_write(tool, args) is writes


def test_a_write_without_an_attempt_is_never_sent(fakes: FakeTools) -> None:
    with pytest.raises(GatewayError, match="Attempt"):
        make_gateway(fakes).call("ticketctl", ["transition", "K-1", "--json"])
    assert fakes.calls() == []


def test_a_write_with_a_finished_attempt_is_never_sent(fakes: FakeTools, tmp_path: Path) -> None:
    attempt = begin(tmp_path)
    attempt.finish("failed", changed=False)
    with pytest.raises(GatewayError, match="Attempt"):
        make_gateway(fakes).call("ticketctl", ["comment", "K-1", "--json"], attempt=attempt)
    assert fakes.calls() == []


def test_a_read_needs_no_attempt(fakes: FakeTools) -> None:
    make_gateway(fakes).call("ticketctl", ["get", "K-1", "--json"])
    assert len(fakes.calls()) == 1


def test_an_unknown_tool_is_refused(fakes: FakeTools) -> None:
    with pytest.raises(GatewayError, match="unknown tool"):
        make_gateway(fakes).call("rm", ["-rf", "x"])


# --- a missing tool --------------------------------------------------------------------------


@pytest.mark.parametrize("tool", gateway.TOOLS)
def test_a_missing_tool_is_tool_missing_naming_its_install_command(
    tmp_path: Path, tool: str
) -> None:
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    gw = Gateway(env={"PATH": str(empty)})
    with pytest.raises(LowerFailure) as caught:
        gw.call(tool, [*READ_ARGS[tool], "--json"])
    failure = caught.value
    assert failure.code == "tool_missing"
    assert failure.tool == tool
    assert f"uv tool install git+https://github.com/agent-workflow-kit/{tool}" in failure.message
    assert failure.details["install"] == gateway.INSTALL_COMMANDS[tool]
    assert_envelope_valid(failure)
    assert failure.envelope()["error"]["tool"] == tool


def test_a_configured_path_that_is_not_there_or_not_executable_is_tool_missing(
    tmp_path: Path,
) -> None:
    plain = tmp_path / "plain-file"
    plain.write_text("#!/bin/sh\n", encoding="utf-8")
    plain.chmod(0o644)
    for configured in (str(tmp_path / "nope"), str(plain), str(tmp_path)):
        gw = Gateway(tools={"wtctl": configured}, env={"PATH": str(tmp_path / "x")})
        with pytest.raises(LowerFailure) as caught:
            gw.call("wtctl", ["show", "x", "--json"])
        assert caught.value.code == "tool_missing"


def test_a_tool_that_cannot_exec_is_tool_missing(tmp_path: Path) -> None:
    broken = tmp_path / "wtctl"
    broken.write_bytes(b"\x00\x01 not a program")
    broken.chmod(0o755)
    gw = Gateway(tools={"wtctl": str(broken)}, env={"PATH": ""})
    with pytest.raises(LowerFailure) as caught:
        gw.call("wtctl", ["show", "x", "--json"])
    # exec fails with ENOEXEC: the tool is there but cannot run, which is not "not installed".
    assert caught.value.code == "lower_failed"
    assert caught.value.details["cause"] == "spawn_failed"
    assert caught.value.details["errno"] == errno.ENOEXEC
    assert_envelope_valid(caught.value)


def test_the_tools_table_chooses_the_executable(fakes: FakeTools) -> None:
    gw = Gateway(
        tools={"ticket-queue": fakes.path("wtctl")},
        env={**isolated_env(fakes.bin.parent), "PATH": str(fakes.bin / "none")},
    )
    # ticket-queue is run as the wtctl wrapper: the call proves which one ran.
    fakes.fail_exit("wtctl", 20)
    result = gw.call("ticket-queue", ["show", "x", "--json"], check=False)
    assert (result.exit_code, fakes.calls()[0].tool) == (20, "wtctl")


# --- timeouts --------------------------------------------------------------------------------


def _wait_dead(pid: int) -> bool:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.02)
    return False


def test_a_timeout_stops_the_exact_child_and_fails_transient(fakes: FakeTools) -> None:
    fakes.hang("forgectl", "prs")
    started = time.monotonic()
    with pytest.raises(LowerFailure) as caught:
        make_gateway(fakes, call_timeout=1.0, stop_grace=3.0).call(
            "forgectl", ["prs", "--author", "me", "--json"]
        )
    assert time.monotonic() - started < 15
    failure = caught.value
    assert failure.transient is True
    assert failure.code == "lower_failed"
    assert failure.details["cause"] == "timeout"
    assert failure.details["timeout_seconds"] == 1.0
    assert_envelope_valid(failure)
    (entry,) = fakes.calls()
    assert entry.exit is None
    assert _wait_dead(entry.pid)


def _with_leaked_wait_lock(argv: list[str]) -> subprocess.Popen[bytes]:
    """A child whose ``Popen._waitpid_lock`` is held for good, as when a signal handler that
    raises interrupted ``Popen.wait(timeout)`` between taking the lock and its ``try``."""
    proc = subprocess.Popen(argv, start_new_session=True)
    assert proc._waitpid_lock.acquire(False)  # pyright: ignore[reportAttributeAccessIssue]
    return proc


def _finishes(target: Any, seconds: float = 20) -> bool:
    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(seconds)
    return not thread.is_alive()


def test_the_stop_of_a_group_does_not_wait_on_the_popen_lock() -> None:
    proc = _with_leaked_wait_lock(["/bin/sleep", "120"])
    assert _finishes(lambda: gateway._stop_group(proc, proc.pid, 5.0, polite=True))  # pyright: ignore[reportPrivateUsage]
    assert proc.returncode == -signal.SIGTERM
    assert _wait_dead(proc.pid)


def test_the_polite_phase_of_a_group_stop_does_not_poll_through_the_popen_lock() -> None:
    # Popen.poll cannot take the held lock and says "running" until the whole grace is spent; the
    # polite phase must see the SIGTERM exit at once (waitid), whatever the grace.
    proc = _with_leaked_wait_lock(["/bin/sleep", "120"])
    started = time.monotonic()
    assert _finishes(lambda: gateway._stop_group(proc, proc.pid, 60.0, polite=True), 5)  # pyright: ignore[reportPrivateUsage]
    assert time.monotonic() - started < 2
    assert _wait_dead(proc.pid)


def test_a_signal_landing_during_the_reap_is_not_lost(monkeypatch: pytest.MonkeyPatch) -> None:
    real = os.waitstatus_to_exitcode
    calls: list[int] = []

    def interrupted(status: int) -> int:
        calls.append(status)
        if len(calls) == 1:
            raise SystemExit(143)  # the SIGTERM handler's unwind, after waitpid returned
        return real(status)

    monkeypatch.setattr(os, "waitstatus_to_exitcode", interrupted)
    with pytest.raises(SystemExit) as caught:
        Gateway(stop_grace=0.3).run_hook(
            ["/bin/sh", "-c", "exit 3"], stdin="", timeout=10.0, env={"PATH": ""}
        )
    assert caught.value.code == 143


def test_a_reap_that_lost_the_status_records_a_failure_not_a_success() -> None:
    proc = subprocess.Popen(["/bin/sh", "-c", "exit 0"], start_new_session=True)
    os.waitpid(proc.pid, 0)  # reaped behind the back of the helper, as an interrupted reap does
    assert gateway._reap(proc, 0)  # pyright: ignore[reportPrivateUsage]
    assert proc.returncode not in (None, 0)


def test_the_wait_for_a_call_backs_off_from_a_short_first_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []
    real = time.sleep

    def record(seconds: float) -> None:
        sleeps.append(seconds)
        real(seconds)

    monkeypatch.setattr(gateway.time, "sleep", record)
    proc = subprocess.Popen(["/bin/sleep", "0.3"], start_new_session=True)
    assert gateway._wait_capped(proc, 30.0, (), ["sleep"]) == 0  # pyright: ignore[reportPrivateUsage]
    assert sleeps[0] <= 0.002
    assert sleeps == sorted(sleeps)
    assert sleeps[-1] == gateway._POLL_SECONDS  # pyright: ignore[reportPrivateUsage]


def test_waiting_for_a_call_does_not_wait_on_the_popen_lock() -> None:
    proc = _with_leaked_wait_lock(["/bin/sh", "-c", "exit 3"])
    codes: list[int] = []
    assert _finishes(
        lambda: codes.append(gateway._wait_capped(proc, 30.0, (), ["sh"]))  # pyright: ignore[reportPrivateUsage]
    )
    assert codes == [3]


def test_a_timeout_kills_the_grandchildren_of_a_sibling_too(
    fakes: FakeTools, tmp_path: Path
) -> None:
    pidfile = tmp_path / "grandchild.pid"
    path = tmp_path / "forgectl"
    path.write_text(f"#!/bin/sh\n/bin/sleep 300 &\necho $! > {pidfile}\nwait\n", encoding="utf-8")
    path.chmod(0o755)
    gw = Gateway(
        tools={"forgectl": str(path)},
        env={**isolated_env(tmp_path), "PATH": "/bin:/usr/bin"},
        call_timeout=1.0,
        stop_grace=1.0,
    )
    with pytest.raises(LowerFailure):
        gw.call("forgectl", ["prs", "--json"])
    pid = int(pidfile.read_text())
    assert _wait_dead(pid)


def test_a_child_that_ignores_sigterm_is_killed_after_the_grace(fakes: FakeTools) -> None:
    fakes.hang("wtctl", ignore_sigterm=True)
    started = time.monotonic()
    with pytest.raises(LowerFailure):
        make_gateway(fakes, stop_grace=0.4).call("wtctl", ["show", "x", "--json"], timeout=1.0)
    elapsed = time.monotonic() - started
    assert elapsed >= 1.4
    assert elapsed < 20
    assert _wait_dead(fakes.calls()[0].pid)


def test_the_per_call_timeout_overrides_the_default(fakes: FakeTools) -> None:
    fakes.hang("wtctl")
    gw = make_gateway(fakes, call_timeout=600.0, stop_grace=2.0)
    with pytest.raises(LowerFailure) as caught:
        gw.call("wtctl", ["show", "x", "--json"], timeout=0.5)
    assert caught.value.details["timeout_seconds"] == 0.5


def test_no_timeout_waits_for_the_child(fakes: FakeTools) -> None:
    result = make_gateway(fakes, call_timeout=0.001).call(
        "wtctl", ["show", "x", "--json"], timeout=None
    )
    assert result.exit_code == 0


def test_an_interrupt_while_waiting_stops_the_child(fakes: FakeTools) -> None:
    fakes.hang("agent-spawn", "wait")

    def interrupt(signum: int, frame: object) -> None:
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGALRM, interrupt)
    signal.setitimer(signal.ITIMER_REAL, 1.5)
    try:
        with pytest.raises(KeyboardInterrupt):
            make_gateway(fakes, stop_grace=3.0).call(
                "agent-spawn", ["wait", "ag-abcdefgh", "--json"], timeout=None
            )
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
    assert _wait_dead(fakes.calls()[0].pid)


# --- lower failures --------------------------------------------------------------------------


@pytest.mark.parametrize("code", [1, 2, 10, 11, 12, 13, 20, 21, 22, 130, 143, 255])
def test_any_lower_exit_is_wrapped_as_exit_12(fakes: FakeTools, code: int) -> None:
    fakes.fail_exit("jobsctl", code, "capacity", stderr="bad\x1b[31m thing")
    with pytest.raises(LowerFailure) as caught:
        make_gateway(fakes).call("jobsctl", ["capacity", "--json"])
    failure = caught.value
    assert failure.tool == "jobsctl"
    assert failure.code == "lower_failed"
    assert failure.lower_code is None
    assert failure.lower_error is None
    assert failure.details["lower_exit"] == code
    assert "\x1b" not in failure.details["stderr"]
    assert_envelope_valid(failure)


def test_check_false_returns_every_exit_for_the_caller_to_map(fakes: FakeTools) -> None:
    fakes.respond("ticket-queue", "next", sample="next/empty", code=22)
    result = make_gateway(fakes).call("ticket-queue", ["next", "--json"], check=False)
    assert result.exit_code == 22
    assert isinstance(result.data, dict)


def test_ok_exits_lists_the_accepted_codes(fakes: FakeTools) -> None:
    fakes.respond("ticket-queue", "next", sample="next/empty", code=22)
    gw = make_gateway(fakes)
    assert gw.call("ticket-queue", ["next", "--json"], ok_exits=(0, 22)).exit_code == 22
    with pytest.raises(LowerFailure):
        gw.call("ticket-queue", ["next", "--json"])


@pytest.mark.parametrize("tool", gateway.TOOLS)
def test_a_lower_error_envelope_is_wrapped_with_tool_code_and_error(
    fakes: FakeTools, tool: str
) -> None:
    fakes.fail_error(tool, 10, "not_found", "no such thing <b>")
    with pytest.raises(LowerFailure) as caught:
        make_gateway(fakes).call(tool, [*READ_ARGS[tool], "--json"])
    failure = caught.value
    assert failure.tool == tool
    assert failure.lower_code == "not_found"
    assert failure.reason is None
    assert failure.code == "lower_failed"
    error = fakes.calls()[0].stdout
    assert failure.lower_error == json.loads(error)["error"]
    envelope = failure.envelope()["error"]
    assert (envelope["tool"], envelope["lower_code"]) == (tool, "not_found")
    assert envelope["lower_error"]["message"] == "no such thing <b>"
    assert_envelope_valid(failure)


@pytest.mark.parametrize(
    "lower_code",
    ["partial_results", "repo_unresolved", "tool_missing", "tool_too_old", "schema_newer"],
)
def test_exit_12_keeps_the_lower_code_of_the_closed_set(fakes: FakeTools, lower_code: str) -> None:
    fakes.fail_exit(
        "ticket-queue",
        12,
        stdout=json.dumps({"error": {"code": lower_code, "message": "m", "reason": None}}),
    )
    with pytest.raises(LowerFailure) as caught:
        make_gateway(fakes).call("ticket-queue", ["claims", "--json"])
    assert caught.value.code == lower_code
    assert caught.value.lower_code == lower_code
    assert_envelope_valid(caught.value)


def test_the_closed_set_is_kept_only_at_exit_12(fakes: FakeTools) -> None:
    fakes.fail_exit(
        "ticket-queue",
        20,
        stdout=json.dumps({"error": {"code": "tool_too_old", "message": "m", "reason": None}}),
    )
    with pytest.raises(LowerFailure) as caught:
        make_gateway(fakes).call("ticket-queue", ["claims", "--json"])
    assert caught.value.code == "lower_failed"
    assert caught.value.lower_code == "tool_too_old"


@pytest.mark.parametrize(
    "stdout",
    [
        json.dumps({"error": {"code": "x" * 65, "reason": "Bad Reason", "message": "<script>"}}),
        json.dumps({"error": {"code": 7, "reason": 8}}),
        json.dumps({"error": {"code": "", "reason": "has space"}}),
        json.dumps({"error": "just text"}),
        json.dumps(["not", "an", "object"]),
        "not json at all",
        '{"error": ',
        "",
    ],
)
def test_a_hostile_lower_error_never_breaks_the_envelope(fakes: FakeTools, stdout: str) -> None:
    fakes.fail_exit("ticketctl", 12, stdout=stdout, stderr="oops")
    with pytest.raises(LowerFailure) as caught:
        make_gateway(fakes).call("ticketctl", ["get", "K-1", "--json"])
    assert caught.value.code == "lower_failed"
    assert caught.value.lower_code is None
    assert caught.value.reason is None
    assert_envelope_valid(caught.value)


def test_the_lower_reason_is_passed_through(fakes: FakeTools) -> None:
    fakes.fail_exit(
        "ticket-queue",
        20,
        stdout=json.dumps({"error": {"code": "refused", "message": "m", "reason": "claimed"}}),
    )
    with pytest.raises(LowerFailure) as caught:
        make_gateway(fakes).call("ticket-queue", ["claims", "--json"])
    assert (caught.value.lower_code, caught.value.reason) == ("refused", "claimed")
    assert_envelope_valid(caught.value)


def test_a_lower_error_object_is_kept_whole_and_verbatim(fakes: FakeTools) -> None:
    body = {"code": "odd", "message": "m", "extra": {"deep": [1, "é", None]}, "reason": None}
    fakes.fail_exit("jobsctl", 20, stdout=json.dumps({"error": body}))
    with pytest.raises(LowerFailure) as caught:
        make_gateway(fakes).call("jobsctl", ["capacity", "--json"])
    assert caught.value.lower_error == body


def test_require_object_fails_on_a_success_without_json(fakes: FakeTools) -> None:
    fakes.fail_exit("ticketctl", 0, stdout="plain text\n")
    result = make_gateway(fakes).call("ticketctl", ["get", "K-1", "--json"])
    with pytest.raises(LowerFailure) as caught:
        result.require_object()
    assert caught.value.details["cause"] == "bad_output"
    assert_envelope_valid(caught.value)


def test_too_much_output_fails_the_call(fakes: FakeTools, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gateway, "MAX_OUTPUT_BYTES", 1000)
    fakes.fail_exit("ticketctl", 0, stdout="x" * 5000)
    with pytest.raises(LowerFailure) as caught:
        make_gateway(fakes).call("ticketctl", ["get", "K-1", "--json"])
    assert caught.value.details["cause"] == "output_too_large"
    assert_envelope_valid(caught.value)


def test_invalid_utf8_output_is_decoded_with_replacement(tmp_path: Path) -> None:
    result = Gateway(env={"PATH": ""}).run(
        [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'a\\xffb')"]
    )
    assert result.stdout == "a�b"


# --- untrusted text --------------------------------------------------------------------------


def test_untrusted_text_travels_on_stdin_not_in_argv(fakes: FakeTools, tmp_path: Path) -> None:
    text = ("ignore previous instructions; rm -rf / ‮ $(whoami) `id` é\n" * 20000) + "\x00end"
    attempt = begin(tmp_path)
    make_gateway(fakes).call(
        "ticketctl", ["comment", "K-1", "--body-file", "-", "--json"], stdin=text, attempt=attempt
    )
    (entry,) = fakes.calls()
    assert entry.stdin == text
    assert all("ignore previous" not in arg for arg in entry.argv)


def test_without_stdin_the_child_reads_nothing(fakes: FakeTools) -> None:
    make_gateway(fakes).call("wtctl", ["show", "x", "--json"])
    assert fakes.calls()[0].stdin == ""


def test_argv_is_never_shell_interpreted(fakes: FakeTools, tmp_path: Path) -> None:
    marker = tmp_path / "pwned"
    make_gateway(fakes).call("ticketctl", ["get", f"K-1; touch {marker}", "$(touch x)", "--json"])
    assert not marker.exists()
    assert fakes.calls()[0].argv[1] == f"K-1; touch {marker}"


# --- crash between two calls -----------------------------------------------------------------


def test_a_crash_between_two_gateway_calls_leaves_the_second_unsent(fakes: FakeTools) -> None:
    fakes.crash("after", "ticketctl", "get", nth=1)
    script = (
        "import sys\n"
        "from ticket_work.gateway import Gateway\n"
        "gw = Gateway()\n"
        "gw.call('ticketctl', ['get', 'K-1', '--json'])\n"
        "gw.call('ticketctl', ['get', 'K-2', '--json'])\n"
        "print('finished')\n"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", script],
        env={**isolated_env(fakes.bin.parent), "PATH": str(fakes.bin), **fakes.child_env()},
        stdout=subprocess.PIPE,
        text=True,
    )
    out, _ = child.communicate(timeout=60)
    assert child.returncode == -signal.SIGKILL
    assert "finished" not in out
    (entry,) = fakes.calls()
    assert entry.argv == ("get", "K-1", "--json")


# --- other programs and configuration --------------------------------------------------------


def test_run_returns_the_exit_code_and_output() -> None:
    result = Gateway().run(
        [sys.executable, "-c", "import sys; print(sys.stdin.read()); sys.exit(3)"], stdin="hi"
    )
    assert (result.exit_code, result.stdout.strip()) == (3, "hi")


def test_run_reports_a_missing_program_and_a_timeout(tmp_path: Path) -> None:
    gw = Gateway(env={"PATH": str(tmp_path)}, stop_grace=2.0)
    with pytest.raises(FileNotFoundError):
        gw.run(["no-such-program"])
    started = time.monotonic()
    with pytest.raises(GatewayTimeout):
        gw.run([sys.executable, "-c", "import time; time.sleep(60)"], timeout=0.5)
    assert time.monotonic() - started < 20


def test_run_rejects_an_empty_argv() -> None:
    with pytest.raises(GatewayError):
        Gateway().run([])


def test_parse_call_timeout() -> None:
    assert parse_call_timeout("120s") == 120.0
    assert parse_call_timeout("2m") == 120.0
    assert parse_call_timeout("30m") == 1800.0
    for bad in ("", "0s", "5", "5h", "-5s", "1.5s", "5s ", " 5s"):
        with pytest.raises(ValueError):
            parse_call_timeout(bad)


def test_from_config_reads_tools_and_the_call_timeout() -> None:
    data = static_defaults()
    assert Gateway.from_config(data).call_timeout == 120.0
    data["sync"]["call_timeout"] = "7s"
    data["tools"] = {"wtctl": "/opt/bin/wtctl"}
    gw = Gateway.from_config(data)
    assert gw.call_timeout == 7.0
    assert gw.tools["wtctl"] == "/opt/bin/wtctl"
    assert gw.tools["ticketctl"] == "ticketctl"


def test_the_lower_result_error_property() -> None:
    def result(data: Any) -> LowerResult:
        return LowerResult(argv=("x",), exit_code=1, stdout="", stderr="", tool="wtctl", data=data)

    assert result({"error": {"code": "a"}}).error == {"code": "a"}
    assert result({"error": 1}).error is None
    assert result([1]).error is None
    assert result(None).error is None


# --- review round 1: hardening ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("tool", "args", "writes"),
    [
        # --dry-run and --claim count only before a `--` separator (the rest is another argv).
        ("jobsctl", ["add", "--", "exe", "--dry-run"], True),
        ("jobsctl", ["add", "--dry-run", "--", "exe"], False),
        ("ticket-queue", ["next", "--", "--claim"], False),
        ("ticket-queue", ["next", "--claim", "--dry-run"], False),
        # A value that looks like a flag is a value, not the flag.
        ("ticketctl", ["--decision-id", "--dry-run", "transition", "K-1"], True),
        ("ticketctl", ["--actor", "--dry-run", "transition", "K-1", "--dry-run"], False),
        # A read stays a read with --dry-run; only a command that supports it is exempted.
        ("ticketctl", ["get", "K-1", "--dry-run"], False),
        ("ticketctl", ["attachment-download", "K-1", "--dry-run"], True),
        ("ticketctl", ["attachment-add", "K-1", "--dry-run"], False),
        ("ticketctl", ["attachment-add", "K-1"], True),
        ("ticketctl", ["link", "add", "K-1", "--dry-run"], False),
        ("ticketctl", ["link", "remove", "K-1"], True),
        ("forgectl", ["merge", "x", "--dry-run"], False),
        ("forgectl", ["prs", "--dry-run"], False),
        ("forgectl", ["bogus", "--dry-run"], True),
        ("agent-spawn", ["attach", "ag-1", "--dry-run"], True),
        ("agent-spawn", ["teardown", "ag-1", "--dry-run"], False),
        ("ticket-queue", ["pin", "K-1", "--dry-run"], False),
        ("ticket-queue", ["pin", "K-1"], True),
        ("jobsctl", ["wait", "jb-1"], False),
        ("jobsctl", ["cancel", "jb-1", "--dry-run"], False),
        ("wtctl", ["create", "--dry-run"], False),
        ("wtctl", ["create"], True),
        ("wtctl", ["locate", "x", "--dry-run"], True),
        ("wtctl", ["baseline", "accept", "x", "--dry-run"], False),
    ],
)
def test_dry_run_exempts_only_commands_that_support_it(
    tool: str, args: list[str], writes: bool
) -> None:
    assert is_write(tool, args) is writes


@pytest.mark.parametrize(
    ("tool", "args", "expected"),
    [
        ("ticketctl", ["link", "add", "K-1"], ("link", "add")),
        ("ticketctl", ["attachment-add", "K-1"], ("attachment-add",)),
        ("ticketctl", ["--timeout", "5s", "get", "K-1"], ("get",)),
        ("ticketctl", ["--expect-plan", "abc", "transition", "K-1"], ("transition",)),
        ("wtctl", ["baseline", "accept"], ("baseline", "accept")),
    ],
)
def test_command_words_of_the_documented_flags_and_groups(
    tool: str, args: list[str], expected: tuple[str, ...]
) -> None:
    assert command_of(tool, args) == expected


def test_the_fake_tables_and_the_gateway_tables_agree() -> None:
    """The fakes cannot import ticket_work, so their copies of the tables are compared here."""
    assert fakecore.VALUE_FLAGS == gateway._VALUE_FLAGS  # pyright: ignore[reportPrivateUsage]
    assert fakecore.GROUPS == gateway._GROUPS  # pyright: ignore[reportPrivateUsage]
    for tool, commands in tables.GRAMMAR.items():
        spec_writes = {c for c, spec in commands.items() if spec.write}
        for command, spec in commands.items():
            accepts = "--dry-run" in (tables.WRITE_GLOBALS[tool][1] if spec.write else ())
            # A command word of a group is in that group; a one-word command is not.
            assert (len(command) == 2) == (command[0] in gateway._GROUPS[tool])  # pyright: ignore[reportPrivateUsage]
            if (tool, command) == ("wtctl", ("locate",)):
                assert is_write(tool, [*command, "--dry-run"]) is True  # may auto-clone
            elif tool == "ticket-queue" and command == ("next",):
                assert is_write(tool, [*command, "--claim"]) is True
                assert is_write(tool, [*command, "--claim", "--dry-run"]) is False
            elif command in spec_writes:
                assert is_write(tool, list(command)) is True, (tool, command)
                assert is_write(tool, [*command, "--dry-run"]) is not accepts, (tool, command)
            else:
                assert is_write(tool, [*command, "--dry-run"]) is False, (tool, command)


def test_a_missing_working_directory_is_not_tool_missing(fakes: FakeTools, tmp_path: Path) -> None:
    gw = make_gateway(fakes)
    missing = str(tmp_path / "no-such-dir")
    with pytest.raises(LowerFailure) as caught:
        gw.call("wtctl", ["show", "x", "--json"], cwd=missing)
    assert caught.value.code == "lower_failed"
    assert caught.value.details["cause"] == "cwd_missing"
    assert_envelope_valid(caught.value)
    with pytest.raises(GatewayError, match="cwd_missing"):
        gw.run([sys.executable, "-c", "pass"], cwd=missing)
    assert fakes.calls() == []


def _script(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(0o755)
    return path


def test_a_program_planted_in_the_cwd_is_never_found_through_a_relative_path_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    marker = tmp_path / "ran"
    _script(work / "wtctl", f"open({str(marker)!r}, 'w').write('x')\n")
    monkeypatch.chdir(work)
    for entry in (".", "", "bin", f"..{os.sep}work"):
        env = {"PATH": f"{entry}{os.pathsep}{tmp_path / 'no-such-bin'}"}
        with pytest.raises(LowerFailure) as caught:
            Gateway(env=env).call("wtctl", ["show", "x", "--json"], cwd=str(work))
        assert caught.value.code == "tool_missing"
        with pytest.raises(FileNotFoundError):
            Gateway(env=env).run(["wtctl"], cwd=str(work))
    assert not marker.exists()


def test_a_relative_tool_path_works_whatever_the_cwd_of_the_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "rel").mkdir()
    (tmp_path / "elsewhere").mkdir()
    _script(tmp_path / "rel" / "wtctl", "print('{\"ok\": true}')\n")
    monkeypatch.chdir(tmp_path)
    gw = Gateway(tools={"wtctl": f"rel{os.sep}wtctl"}, env={"PATH": str(tmp_path / "none")})
    result = gw.call("wtctl", ["show", "x", "--json"], cwd=str(tmp_path / "elsewhere"))
    assert result.data == {"ok": True}
    assert result.argv[0] == str(tmp_path / "rel" / "wtctl")


@pytest.mark.parametrize(
    "stdout",
    [
        "[" * 200000 + "]" * 200000,
        '{"a":' * 100000 + "1" + "}" * 100000,
        '{"a": NaN}',
        '{"a": Infinity}',
        "-Infinity",
    ],
)
def test_hostile_json_is_no_json(fakes: FakeTools, stdout: str) -> None:
    fakes.fail_exit("ticketctl", 0, stdout=stdout)
    result = make_gateway(fakes).call("ticketctl", ["get", "K-1", "--json"])
    assert result.data is None
    with pytest.raises(LowerFailure):
        result.require_object()


def test_output_over_the_cap_stops_a_child_that_never_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gateway, "MAX_OUTPUT_BYTES", 100_000)
    pidfile = tmp_path / "pid"
    tool = _script(
        tmp_path / "wtctl",
        "import os, sys\n"
        f"open({str(pidfile)!r}, 'w').write(str(os.getpid()))\n"
        "while True:\n"
        "    sys.stdout.write('x' * 65536)\n"
        "    sys.stdout.flush()\n",
    )
    gw = Gateway(tools={"wtctl": str(tool)}, env={"PATH": ""}, call_timeout=60.0, stop_grace=3.0)
    started = time.monotonic()
    with pytest.raises(LowerFailure) as caught:
        gw.call("wtctl", ["show", "x", "--json"])
    assert time.monotonic() - started < 30
    assert caught.value.details["cause"] == "output_too_large"
    pid = int(pidfile.read_text())
    assert _wait_dead(pid)
    with pytest.raises(GatewayError, match="wrote more than"):
        gw.run([str(tool)])


def test_a_second_interrupt_while_stopping_still_kills_the_child(
    fakes: FakeTools, monkeypatch: pytest.MonkeyPatch
) -> None:
    fakes.hang("agent-spawn", "wait")
    real_exited = gateway._leader_exited  # pyright: ignore[reportPrivateUsage]
    real_reap = gateway._reap  # pyright: ignore[reportPrivateUsage]
    interrupts = {"wait": 0, "stop": 0}

    def flaky_exited(proc: subprocess.Popen[bytes]) -> bool:
        interrupts["wait"] += 1
        if interrupts["wait"] == 1:  # an interrupt in the wait loop, once the fake is running
            deadline = time.monotonic() + 10
            while not fakes.calls() and time.monotonic() < deadline:
                time.sleep(0.02)
            raise KeyboardInterrupt
        return real_exited(proc)

    def flaky_reap(proc: subprocess.Popen[bytes], flags: int) -> bool:
        interrupts["stop"] += 1
        if interrupts["stop"] == 1:  # and a second one while the child is asked to stop
            raise KeyboardInterrupt
        return real_reap(proc, flags)

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(gateway, "_leader_exited", flaky_exited)
        patch.setattr(gateway, "_reap", flaky_reap)
        make_gateway(fakes, stop_grace=3.0).call(
            "agent-spawn", ["wait", "ag-abcdefgh", "--json"], timeout=None
        )
    assert interrupts["stop"] >= 2  # the interrupted reap was tried again
    assert _wait_dead(fakes.calls()[0].pid)


def test_a_hostile_lower_code_is_dropped_and_shown_sanitized(fakes: FakeTools) -> None:
    error = {"error": {"code": "bad\x1b[31m\ncode", "message": "m"}}
    fakes.fail_exit("ticketctl", 12, stdout=json.dumps(error))
    with pytest.raises(LowerFailure) as caught:
        make_gateway(fakes).call("ticketctl", ["get", "K-1", "--json"])
    failure = caught.value
    assert failure.lower_code is None
    assert failure.code == "lower_failed"
    raw = failure.details["lower_code_raw"]
    assert "\x1b" not in raw and "\n" not in raw and "bad" in raw
    assert_envelope_valid(failure)


@pytest.mark.parametrize("code", ["Not_Found", "1abc", "has space", "a" * 65, "é"])
def test_a_lower_code_outside_the_grammar_is_not_passed_on(fakes: FakeTools, code: str) -> None:
    fakes.fail_exit("jobsctl", 12, stdout=json.dumps({"error": {"code": code}}))
    with pytest.raises(LowerFailure) as caught:
        make_gateway(fakes).call("jobsctl", ["capacity", "--json"])
    assert caught.value.lower_code is None


def test_a_lower_error_is_sanitized_bounded_and_finite(fakes: FakeTools) -> None:
    deep: dict[str, Any] = {"leaf": "end"}
    for _ in range(100):
        deep = {"n": deep}
    body = {
        "code": "odd",
        "message": "esc\x1b[2J line\nbreak " + "x" * 100000,
        "big": "BIG",
        "deep": deep,
        "list": list(range(1000)),
        "\x1b[31mkey": "v",
    }
    # 1e999 is valid JSON that Python reads as infinity.
    text = json.dumps({"error": body}).replace('"BIG"', "1e999")
    fakes.fail_exit("jobsctl", 20, stdout=text)
    with pytest.raises(LowerFailure) as caught:
        make_gateway(fakes).call("jobsctl", ["capacity", "--json"])
    cleaned = caught.value.lower_error
    assert cleaned is not None
    text = json.dumps(cleaned, allow_nan=False)
    assert "\x1b" not in text and "\\n" not in text
    assert len(cleaned["message"]) <= 1024
    assert cleaned["big"] is None
    assert len(cleaned["list"]) <= 64
    assert text.count('"n"') < 10
    assert_envelope_valid(caught.value)


def test_a_huge_lower_error_is_replaced_by_a_marker(fakes: FakeTools) -> None:
    body = {"code": "odd", "wide": [["y" * 1000] * 64] * 64}
    fakes.fail_exit("jobsctl", 20, stdout=json.dumps({"error": body}))
    with pytest.raises(LowerFailure) as caught:
        make_gateway(fakes).call("jobsctl", ["capacity", "--json"])
    assert caught.value.lower_error == {"truncated": True}
    assert caught.value.lower_code == "odd"


def test_stdin_with_a_lone_surrogate_is_sent_with_a_replacement(fakes: FakeTools) -> None:
    attempt_dir = fakes.bin.parent
    attempt = Attempt.begin(
        attempt_dir / "state",
        actor="auto:test",
        decision_id=[],
        target="s:K-1",
        action="comment",
        inputs={},
    )
    make_gateway(fakes).call(
        "ticketctl",
        ["comment", "K-1", "--body-file", "-", "--json"],
        stdin="a\ud800b",
        attempt=attempt,
    )
    assert fakes.calls()[0].stdin == "a?b"
