"""``stop`` as a process matter: the foreground run is signaled by its stored PID and start time
only (SIGTERM, then SIGKILL of that same PID), and a crash at any step is repaired by running
``stop`` again. Every process a test starts is recorded and ended by its exact PID."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.fakes import FakeTools
from tests.repairfix import foreground_marker
from tests.startfix import StartEnv
from tests.stopfix import (
    STOPPED_AUTO,
    events,
    open_record,
    phase,
    prime_rule,
    releases,
    stop,
    stop_child,
    stop_env,
    writes,
)
from ticket_work import stop as stop_module
from ticket_work import workstore
from ticket_work.leases import ProcessProbe

QUIET = "import time; time.sleep(120)"
DEAF = (
    "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    "print('up', flush=True); time.sleep(120)"
)


@pytest.fixture
def children() -> Iterator[list[subprocess.Popen[str]]]:
    """The processes of a test; each is reaped by a thread (it is our child) and, if it is still
    alive at the end, ended by its own handle."""
    started: list[subprocess.Popen[str]] = []
    yield started
    for child in started:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=30)


def spawn(children: list[subprocess.Popen[str]], code: str) -> tuple[subprocess.Popen[str], str]:
    child = subprocess.Popen(
        [sys.executable, "-c", code], stdout=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL
    )
    children.append(child)
    assert child.stdout is not None
    if "print('up'" in code:
        assert child.stdout.readline().strip() == "up"  # the handler is installed
    start = ProcessProbe().start_of(child.pid)
    assert start is not None
    threading.Thread(target=child.wait, daemon=True).start()  # a zombie must not look alive
    return child, start


def foreground_env(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    marker: dict[str, object],
    **kw: Any,
) -> StartEnv:
    env = stop_env(monkeypatch, fakes, tmp_path, job=marker, agent=False, **kw)
    return env


@pytest.fixture
def kills(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, int]]:
    """Every ``os.kill`` of ``stop`` (it still sends the signal)."""
    sent: list[tuple[int, int]] = []
    real = stop_module._send_signal  # pyright: ignore[reportPrivateUsage]

    def spy(pid: int, number: signal.Signals) -> None:
        sent.append((pid, number))
        real(pid, number)

    monkeypatch.setattr(stop_module, "_send_signal", spy)
    return sent


def test_the_foreground_run_is_ended_by_sigterm_and_the_stop_goes_on(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    children: list[subprocess.Popen[str]],
    kills: list[tuple[int, int]],
) -> None:
    child, start = spawn(children, QUIET)
    env = foreground_env(monkeypatch, fakes, tmp_path, foreground_marker(child.pid, start))
    code, out = stop(env, capsys)
    assert code == 0, out
    assert kills == [(child.pid, signal.SIGTERM)]
    assert child.wait(timeout=30) == -signal.SIGTERM
    assert phase(env) == "stopped" and env.calls("jobsctl") == []  # no job id: no jobsctl at all
    assert len(releases(env)) == 1


def test_a_run_that_ignores_sigterm_is_killed_by_the_same_pid_afterwards(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    children: list[subprocess.Popen[str]],
    kills: list[tuple[int, int]],
) -> None:
    monkeypatch.setattr(stop_module, "TERM_WAIT", 0.3)
    child, start = spawn(children, DEAF)
    env = foreground_env(monkeypatch, fakes, tmp_path, foreground_marker(child.pid, start))
    code, out = stop(env, capsys)
    assert code == 0, out
    assert kills == [(child.pid, signal.SIGTERM), (child.pid, signal.SIGKILL)]
    assert child.wait(timeout=30) == -signal.SIGKILL
    assert phase(env) == "stopped"


def test_a_run_that_survives_both_signals_refuses_with_live(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    children: list[subprocess.Popen[str]],
) -> None:
    monkeypatch.setattr(stop_module, "TERM_WAIT", 0.2)
    monkeypatch.setattr(stop_module, "KILL_WAIT", 0.2)
    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(stop_module, "_send_signal", lambda pid, number: sent.append((pid, number)))
    child, start = spawn(children, QUIET)
    env = foreground_env(monkeypatch, fakes, tmp_path, foreground_marker(child.pid, start))
    code, out = stop(env, capsys)
    assert code == 20 and out["error"]["reason"] == "live"
    assert out["error"]["details"] == {"cause": "signal_ignored"}
    assert child.poll() is None and phase(env) == "starting" and releases(env) == []
    assert [n for _, n in sent] == [signal.SIGTERM, signal.SIGKILL]


def test_a_reused_pid_is_never_signaled(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    children: list[subprocess.Popen[str]],
    kills: list[tuple[int, int]],
) -> None:
    child, start = spawn(children, QUIET)
    env = foreground_env(
        monkeypatch, fakes, tmp_path, foreground_marker(child.pid, start + "-another")
    )
    code, out = stop(env, capsys)
    assert code == 0, out  # the marker's process is gone: the PID belongs to somebody else now
    assert kills == [] and child.poll() is None
    assert phase(env) == "stopped"


def test_a_marker_without_a_start_time_cannot_be_told_from_another_process(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    children: list[subprocess.Popen[str]],
    kills: list[tuple[int, int]],
) -> None:
    child, _ = spawn(children, QUIET)
    env = foreground_env(monkeypatch, fakes, tmp_path, foreground_marker(child.pid, None))
    open_record(env, "launch", job_id="jb-aaaaaaaa")
    code, out = stop(env, capsys)
    assert code == 20 and out["error"]["details"] == {"cause": "unverifiable"}
    assert kills == [] and child.poll() is None and phase(env) == "starting"
    # the refusal comes before step 1: the record is still open, and a dry run refuses too
    assert [p["status"] for p in env.pending()] == ["open"]
    code, out = stop(env, capsys, "--dry-run")
    assert code == 20 and out["error"]["details"] == {"cause": "unverifiable"}


@pytest.mark.parametrize("pid", [0, 1, -5, True, "7", None])
def test_a_marker_that_names_no_usable_pid_refuses_before_anything_is_written(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    kills: list[tuple[int, int]],
    pid: object,
) -> None:
    marker = {"id": None, "status": "running", "foreground": True, "pid": pid, "pid_start": "x"}
    env = foreground_env(monkeypatch, fakes, tmp_path, marker)
    code, out = stop(env, capsys)
    assert code == 20 and out["error"]["details"] == {"cause": "unverifiable"}
    assert kills == [] and phase(env) == "starting" and releases(env) == []


def test_the_stop_never_signals_its_own_process_and_refuses(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    kills: list[tuple[int, int]],
) -> None:
    start = ProcessProbe().start_of(os.getpid())
    assert start is not None
    env = foreground_env(monkeypatch, fakes, tmp_path, foreground_marker(os.getpid(), start))
    code, out = stop(env, capsys)
    assert code == 20 and out["error"]["details"] == {"cause": "unverifiable"} and kills == []


def test_a_dead_foreground_run_is_not_signaled(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    kills: list[tuple[int, int]],
) -> None:
    from tests.repairfix import dead_pid

    env = foreground_env(monkeypatch, fakes, tmp_path, foreground_marker(dead_pid(), "x"))
    code, _ = stop(env, capsys)
    assert code == 0 and kills == [] and phase(env) == "stopped"


# --- crash injection: every step is repaired by running stop again --------------------------------

CRASHES = [
    ("before", "jobsctl", "cancel"),
    ("after", "jobsctl", "cancel"),
    ("before", "ticket-queue", "release"),
    ("after", "ticket-queue", "release"),
    ("before", "ticketctl", "transition"),
    ("after", "ticketctl", "transition"),
]


@pytest.mark.parametrize(("when", "tool", "command"), CRASHES)
def test_a_crash_at_any_step_is_repaired_by_running_stop_again(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    when: str,
    tool: str,
    command: str,
) -> None:
    env = stop_env(monkeypatch, fakes, tmp_path, rule=STOPPED_AUTO)
    prime_rule(env)
    fakes.crash(
        when, tool, command, argv_has=("--yes",) if command == "transition" else (), first=True
    )
    crashed = stop_child(env)
    assert crashed.returncode == -signal.SIGKILL, crashed.stderr
    fakes.reset_rules()
    env2 = stop_env_again(env)
    again = stop_child(env2)
    assert again.returncode == 0, again.stdout + again.stderr
    assert phase(env) == "stopped"
    row = env.row()
    assert row is not None and row["cleanup_claim"] == "released"
    (event,) = events(env)
    assert event["outcome"] == "applied"
    assert len(writes(env)) in (1, 2)  # a crash after the write lands is a second plan: no more
    final = stop_child(env2)
    assert final.returncode == 0 and json.loads(final.stdout)["stopped"] is True
    assert len(writes(env)) in (1, 2)  # an item already stopped writes nothing again


def stop_env_again(env: StartEnv) -> StartEnv:
    """The same environment with the fakes primed again after ``reset_rules``."""
    from tests.jobfix import prime_job
    from tests.stopfix import _show, job_object  # pyright: ignore[reportPrivateUsage]

    prime_job(env)
    env.fakes.respond("jobsctl", "show", payload=job_object("queued"), validate=False, first=True)
    env.fakes.respond("agent-spawn", "show", payload=_show(), validate=False, first=True)
    prime_rule(env)
    return env


def test_a_crash_between_the_phase_and_the_rule_leaves_a_reserved_event(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
) -> None:
    env = stop_env(monkeypatch, fakes, tmp_path, rule=STOPPED_AUTO)
    prime_rule(env)
    fakes.crash("before", "ticketctl", "get", first=True)
    crashed = stop_child(env)
    assert crashed.returncode == -signal.SIGKILL
    assert phase(env) == "stopped"
    assert workstore.reserved_event(env.store.conn, "main:DEMO-2", "stopped", "once")
