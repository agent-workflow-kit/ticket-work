"""Crash windows and signals of the ``start --auto`` scan loop, as process tests: the real CLI in a
child process that is SIGKILLed just before or after one call to a sibling, or stopped with
SIGTERM, then the state it left and the next run.

Run: DEMO-1 is refused (``untrusted_reporter``), DEMO-2 is started. The windows of the start order
itself are in ``test_start_crash``; these are the windows of the loop around them: between a
refusal and its release, between the release and the next claim, inside the next claim.

A claim a crash leaves behind with no item is an orphan of this store (the orphan sweep of
``sync`` releases it; ticket-queue's claim is local and expires with its TTL), never a leaked
lease and never a second job."""

from __future__ import annotations

import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from tests.autofix import capacity, claims, stranger
from tests.claimfix import next_answer
from tests.fakes import FakeTools
from tests.helpers import isolated_env
from tests.startfix import INSTANCE, StartEnv, make_env

WINDOWS = [
    ("after", "ticket-queue", "next", {"nth": 1}),
    ("after", "ticketctl", "get", {"argv_has": ("DEMO-1",)}),
    ("before", "ticket-queue", "release", {"nth": 1}),
    ("after", "ticket-queue", "release", {"nth": 1}),
    ("before", "ticket-queue", "next", {"nth": 2}),
    ("after", "ticket-queue", "next", {"nth": 2}),
    ("after", "ticketctl", "get", {"argv_has": ("DEMO-2",)}),
    ("after", "jobsctl", "add", {"nth": 2}),  # the real add (the first is the dry run)
]


def arm(env: StartEnv) -> None:
    env.fakes.respond("jobsctl", "capacity", payload=capacity(None))
    stranger(env, "DEMO-1")
    env.prime(key="DEMO-2")
    claims(env, "DEMO-1", "DEMO-2")


def rearm(env: StartEnv) -> None:
    """The same board after a crash, answered by the query (``nth`` counts the calls of the whole
    test, so numbered answers would not restart): no query claims DEMO-1, the query that
    names DEMO-1 claims DEMO-2."""
    env.fakes.respond("jobsctl", "capacity", payload=capacity(None))
    stranger(env, "DEMO-1")
    env.prime(key="DEMO-2")
    env.fakes.respond(
        "ticket-queue",
        "next",
        sample="next/claim-empty",
        code=22,
        argv_has=("key NOT IN ('DEMO-1', 'DEMO-2')",),
    )
    env.fakes.respond(
        "ticket-queue",
        "next",
        payload=next_answer("DEMO-2", holder=env.holder),
        argv_has=("key NOT IN ('DEMO-1')",),
    )
    env.fakes.respond("ticket-queue", "next", payload=next_answer("DEMO-1", holder=env.holder))


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    return make_env(monkeypatch, fakes, tmp_path)


def real_adds(env: StartEnv) -> list[Any]:
    return [c for c in env.calls("jobsctl", "add") if "--dry-run" not in c.argv]


@pytest.mark.parametrize(
    ("when", "tool", "command", "extra"),
    WINDOWS,
    ids=[f"{w}-{t}-{c}-{sorted(x.items())}" for w, t, c, x in WINDOWS],
)
def test_a_crash_in_the_loop_leaves_no_lease_and_the_next_run_starts_one_ticket(
    env: StartEnv, when: str, tool: str, command: str, extra: dict[str, Any]
) -> None:
    env.fakes.crash(when, tool, command, **extra)  # before the answers: the first rule wins
    arm(env)
    proc = env.child("--auto", actor="auto:cron")
    assert proc.returncode == -signal.SIGKILL, (proc.returncode, proc.stderr[-500:])
    assert proc.stdout == "" and "Traceback" not in proc.stderr
    # a ticket the run refused was never stored; nothing was written for a ticket not started
    assert env.row("main:DEMO-1") is None
    assert len(real_adds(env)) <= 1
    # the next run: the lease of the dead process is taken over, one ticket is started
    env.fakes.reset_rules()
    rearm(env)
    proc = env.child("--auto", actor="auto:cron")
    assert proc.returncode in (0, 22), (proc.returncode, proc.stdout[-500:], proc.stderr[-500:])
    assert len(real_adds(env)) == 1  # a ticket is started once, across the crash and the rerun
    row = env.row("main:DEMO-2")
    assert row is not None and row["phase"] in ("starting", "applying")


def wait_for(check: Any, seconds: float = 120) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.2)
    return False


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_a_signal_during_the_second_candidate_releases_its_claim_and_leaves_no_lease(
    env: StartEnv, tmp_path: Path, signum: int
) -> None:
    env.fakes.respond("jobsctl", "capacity", payload=capacity(None))
    stranger(env, "DEMO-1")
    env.fakes.hang("ticketctl", "get", argv_has=("DEMO-2",))
    env.prime(key="DEMO-2")
    claims(env, "DEMO-1", "DEMO-2")
    child = subprocess.Popen(
        [sys.executable, "-m", "ticket_work", *env.args("start", "--auto", actor="auto:cron")],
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
        assert wait_for(
            lambda: any(
                "DEMO-2" in c.argv and c.exit is None for c in env.calls("ticketctl", "get")
            )
        )
        child.send_signal(signum)
        child.communicate(timeout=90)
    finally:
        if child.poll() is None:
            child.kill()
            child.communicate(timeout=30)
    assert child.returncode == 128 + signum
    rel = [c.argv for c in env.calls("ticket-queue", "release")]
    assert len(rel) == 2
    assert "DEMO-1" in rel[0] and "--failed" in rel[0]
    assert "DEMO-2" in rel[1] and "--failed" not in rel[1]  # nothing was stored: given back
    assert env.row("main:DEMO-2") is None and real_adds(env) == []
    assert env.store.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0
