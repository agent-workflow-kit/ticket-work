"""Crash windows of ``sync``, as process tests: a child ``ticket-work sync`` is killed (SIGKILL)
just before or after one call to a sibling, and a later run converges without repeating a write
that landed; a run over the converged store changes nothing. Two syncs at once do not corrupt the
store (docs/interface.md, Sync order, Concurrency)."""

from __future__ import annotations

import json
import signal
from pathlib import Path
from typing import Any

import pytest

from tests.claimfix import listing
from tests.fakes import FakeTools
from tests.jobfix import JOB, add_job_item, child_cli, job_object
from tests.repairfix import no_agent
from tests.restorefix import live, revert_plans
from tests.startfix import ME, WORK_ID, StartEnv, make_env
from tests.test_sync import claims_of, dump

REVERT = ("--yes", "--to=To Do")
CHILD_TIMEOUT = 120


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    made = make_env(monkeypatch, fakes, tmp_path)
    return made


def arm(env: StartEnv, *, status: str = "In Progress", assignee: str | None = ME) -> None:
    """A starting item whose job failed and whose agent never ran: sync restores it."""
    env.fakes.reset_rules()
    env.fakes.respond("ticket-queue", "claims", payload=claims_of(env))
    env.fakes.respond("jobsctl", "show", payload=job_object("failed"))
    live(env, status=status, assignee=assignee)
    revert_plans(env)
    no_agent(env)
    env.fakes.respond("jobsctl", "show", payload=job_object("failed"), first=True)


def child_sync(env: StartEnv) -> tuple[int, str, str]:
    proc = child_cli(env, "sync", actor="auto:cron")
    try:
        out, err = proc.communicate(timeout=CHILD_TIMEOUT)
    finally:
        if proc.poll() is None:  # exactly the process this test started
            proc.kill()
            proc.wait()
    return proc.returncode, out, err


def answered(env: StartEnv, tool: str, command: tuple[str, ...], *has: str) -> int:
    return len(
        [
            c
            for c in env.fakes.calls(tool)
            if c.command == command and c.exit is not None and all(h in c.argv for h in has)
        ]
    )


# (name, when, tool, command, argv_has, ticket after the crash)
WINDOWS = [
    ("before-claims", "before", "ticket-queue", "claims", (), ("In Progress", ME)),
    ("after-claims", "after", "ticket-queue", "claims", (), ("In Progress", ME)),
    ("after-job-show", "after", "jobsctl", "show", (), ("In Progress", ME)),
    ("after-adoption", "after", "agent-spawn", "list", (), ("In Progress", ME)),
    ("before-status-write", "before", "ticketctl", "transition", REVERT, ("In Progress", ME)),
    ("after-status-write", "after", "ticketctl", "transition", REVERT, ("To Do", ME)),
    ("after-assign-write", "after", "ticketctl", "update", ("--yes",), ("To Do", None)),
    ("before-release", "before", "ticket-queue", "release", (), ("To Do", None)),
    ("after-release", "after", "ticket-queue", "release", (), ("To Do", None)),
]


@pytest.mark.parametrize(
    ("when", "tool", "command", "has", "after"),
    [w[1:] for w in WINDOWS],
    ids=[w[0] for w in WINDOWS],
)
def test_a_later_sync_finishes_a_sync_that_was_killed_anywhere(
    env: StartEnv,
    when: str,
    tool: str,
    command: str,
    has: tuple[str, ...],
    after: tuple[str, str | None],
) -> None:
    add_job_item(env, job={"id": JOB, "status": "running", "foreground": False})
    env.store.conn.commit()
    arm(env)
    env.fakes.crash(when, tool, command, argv_has=has, first=True)
    code, out, err = child_sync(env)
    assert code == -signal.SIGKILL, (code, err[-400:])
    landed = answered(env, "ticketctl", ("transition",), *REVERT)
    env.fakes.reset_rules()
    arm(env, status=after[0], assignee=after[1])
    code, out, err = child_sync(env)
    assert code == 0, (out, err[-400:])
    row = env.row()
    assert row is not None and row["phase"] == "failed" and row["restore_state"] == "done"
    assert row["cleanup_claim"] == "released"
    assert answered(env, "ticketctl", ("transition",), *REVERT) - landed <= 1
    assert answered(env, "ticketctl", ("transition",), *REVERT) <= 1
    env.fakes.respond("ticket-queue", "claims", payload=listing(), first=True)  # it was released
    settled, calls = dump(env), len(env.fakes.calls())
    code, out, err = child_sync(env)
    assert code == 0
    now = dump(env)
    changed = {
        (t, k): (a[k], b[k])
        for t in settled
        for a, b in zip(settled[t], now[t], strict=True)
        for k in a
        if a[k] != b[k]
    }
    assert changed == {} and now == settled
    writes = [
        c
        for c in env.fakes.calls()[calls:]
        if c.command and c.command[0] in ("transition", "update", "release", "claim", "cancel")
    ]
    assert [c.argv for c in writes] == []
    assert env.store.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0


def test_two_syncs_at_once_leave_a_consistent_store(env: StartEnv) -> None:
    add_job_item(env, job={"id": JOB, "status": "running", "foreground": False})
    env.store.conn.commit()
    env.fakes.respond("ticket-queue", "claims", payload=claims_of(env))
    env.fakes.respond("jobsctl", "show", payload=job_object("running"))
    env.fakes.respond("agent-spawn", "list", payload={"agents": []})
    first = child_cli(env, "sync", actor="auto:cron")
    second = child_cli(env, "sync", actor="auto:cron")
    outputs: list[dict[str, Any]] = []
    try:
        for proc in (first, second):
            out, err = proc.communicate(timeout=CHILD_TIMEOUT)
            assert proc.returncode == 0, err[-400:]
            outputs.append(json.loads(out))
    finally:
        for proc in (first, second):
            if proc.poll() is None:
                proc.kill()
                proc.wait()
    assert len(outputs) == 2
    row = env.row()
    assert row is not None and row["phase"] == "starting" and json.loads(row["attention"]) == []
    assert env.store.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0
    assert WORK_ID
