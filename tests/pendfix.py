"""Fixtures of the pending-record tests: a board whose ``started`` rule asks, a pending start made
the way cron makes one, and runners for ``confirm`` and ``reject``."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from tests.fakes import FakeTools
from tests.helpers import isolated_env, validate_against
from tests.startfix import (
    INSTANCE,
    KEY,
    SHA_T,
    StartEnv,
    make_env,
    normalized,
    plan_doc,
    ticket_doc,
)
from ticket_work.cli import main

ASK_STARTED = "{to: In Progress, from: [To Do], assign: me, confirm: ask}"
ASK_SPRINT = "{to: In Progress, from: [To Do], assign: me, sprint: 7, confirm: ask}"
IDEMPOTENT_STARTED = "{to: In Progress, from: [To Do, In Progress], assign: me, confirm: ask}"
SHA_NEW = "d" * 64


def ask_env(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    *,
    started: str = ASK_STARTED,
    sprint: bool = False,
    extra: str = "",
) -> StartEnv:
    env = make_env(monkeypatch, fakes, tmp_path, started=started, extra=extra)
    env.prime(sprint=sprint)
    return env


def make_pending(
    env: StartEnv, capsys: pytest.CaptureFixture[str], *args: str, actor: str = "auto:cron"
) -> str:
    """A pending start, as a cron start (an automated actor) records it; returns its id."""
    code, out = env.start(capsys, f"main:{KEY}", *args, actor=actor)
    assert code == 13, out
    pending = out["pending"]
    assert pending["status"] == "open"
    return str(pending["id"])


def run(
    env: StartEnv,
    capsys: pytest.CaptureFixture[str],
    command: str,
    *args: str,
    actor: str = "human:t",
    schema: bool = True,
) -> tuple[int, dict[str, Any]]:
    code = main(env.args(command, *args, actor=actor))
    captured = capsys.readouterr()
    text = captured.out or captured.err
    out = json.loads(text)
    if schema:
        validate_against("cli/error.json" if "error" in out else f"cli/{command}.json", out)
    return code, out


def confirm(
    env: StartEnv, capsys: pytest.CaptureFixture[str], pid: str, *args: str, yes: bool = True
) -> tuple[int, dict[str, Any]]:
    return run(env, capsys, "confirm", *(["--yes"] if yes else []), *args, pid)


def reject(
    env: StartEnv, capsys: pytest.CaptureFixture[str], pid: str, *args: str, yes: bool = True
) -> tuple[int, dict[str, Any]]:
    return run(env, capsys, "reject", *(["--yes"] if yes else []), *args, pid)


FAR_FUTURE = "2999-01-01T00:00:00Z"


def far_expiry(env: StartEnv, pid: str) -> None:
    """Children read the real clock (the tests' fixed one is only in this process): give the
    record an expiry no clock reaches."""
    env.store.conn.execute("UPDATE pending SET expires = ? WHERE id = ?", (FAR_FUTURE, pid))
    env.store.conn.commit()


_SPAWNED: list[subprocess.Popen[str]] = []
_STARTED: dict[int, float] = {}
_MIN_AGE = 1.5


def reap_spawned() -> None:
    """Kill and reap the children a test started and did not wait for (an assertion failed while
    they ran). Only the recorded handles are signaled."""
    spawned = list(_SPAWNED)
    _SPAWNED.clear()
    for child in spawned:
        if child.poll() is None:
            child.kill()
        child.communicate(timeout=30)


def _cpu_ticks(pid: int) -> int:
    stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    fields = stat.rpartition(")")[2].split()
    return int(fields[11]) + int(fields[12])  # utime + stime


def wait_blocked(*children: subprocess.Popen[str], timeout: float = 20.0) -> None:
    """Wait until every child is alive and has stopped using the CPU (it is waiting on the lease
    the test holds): it has lived at least ``_MIN_AGE`` seconds (a slow or descheduled child has
    not reached the wait yet, whatever its CPU time), its CPU time is above zero and does not
    grow over three samples."""
    deadline = time.monotonic() + timeout
    for child in children:
        steady = 0
        last = -1
        while steady < 3 or time.monotonic() - _STARTED[child.pid] < _MIN_AGE:
            assert child.poll() is None, "the child ended before it blocked on the lease"
            assert time.monotonic() < deadline, "the child never blocked on the lease"
            ticks = _cpu_ticks(child.pid)
            steady = steady + 1 if ticks == last and ticks > 0 else 0
            last = ticks
            time.sleep(0.2)


def popen(env: StartEnv, command: str, *args: str, actor: str = "human:t") -> subprocess.Popen[str]:
    """The real CLI in a child process, with the crash fault armed (``fakes.crash``). The caller
    waits for it (``finish``) and the handle's PID is the only one ever signaled."""
    child_env = {
        **isolated_env(env.tmp_path),
        "PATH": str(env.fakes.bin),
        "TICKET_WORK_INSTANCE": INSTANCE,
        **env.fakes.child_env(),
    }
    child = subprocess.Popen(
        [sys.executable, "-m", "ticket_work", *env.args(command, *args, actor=actor)],
        env=child_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    _SPAWNED.append(child)
    _STARTED[child.pid] = time.monotonic()
    return child


def finish(child: subprocess.Popen[str], timeout: float = 120) -> tuple[int, str, str]:
    """Wait for a child; one that does not end is killed by its own PID."""
    try:
        out, err = child.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        child.kill()
        out, err = child.communicate(timeout=30)
        raise
    return child.returncode, out, err


def pending_golden(name: str, out: dict[str, Any]) -> None:
    from tests.helpers import assert_golden

    assert_golden(f"pending/{name}.json", normalized(out))


def stale_plan(env: StartEnv) -> None:
    """The next re-plan of the transition gives another hash (the ticket moved on)."""
    env.fakes.respond(
        "ticketctl",
        "transition",
        payload=plan_doc(
            "transition",
            [
                {"kind": "assign", "account": "me"},
                {"kind": "transition", "transition_id": "41", "to": "In Progress"},
            ],
            SHA_NEW,
        ),
        argv_has=("--dry-run",),
        first=True,
    )


__all__ = [
    "ASK_SPRINT",
    "ASK_STARTED",
    "IDEMPOTENT_STARTED",
    "KEY",
    "SHA_NEW",
    "SHA_T",
    "FAR_FUTURE",
    "ask_env",
    "far_expiry",
    "finish",
    "popen",
    "reap_spawned",
    "wait_blocked",
    "confirm",
    "make_pending",
    "pending_golden",
    "reject",
    "run",
    "stale_plan",
    "ticket_doc",
]
