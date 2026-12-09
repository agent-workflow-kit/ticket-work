"""Crash windows of the restore flow, as process tests: the real CLI runs a ``start`` whose first
write has an unknown outcome (so the restore flow runs inside it), a fault kills that process
(SIGKILL) just before or after one call to a sibling, and a later process (the Repair step's way of
calling the restorer) restores the item it finds ``applying``. The later process must converge to
the same end state without repeating a revert that landed."""

from __future__ import annotations

import json
import signal
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.fakes import FakeTools
from tests.restorefix import (
    FIELDS,
    live,
    restore_direct,
    revert_plans,
    sprint,
)
from tests.startfix import KEY, ME, WORK_ID, StartEnv, make_env
from tests.test_start_apply import SPRINT_STARTED
from ticket_work.claims import ReleaseMode

START_WRITE = ("--yes", "--to=In Progress")
REVERT = ("--yes", "--to=To Do")


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    return make_env(monkeypatch, fakes, tmp_path, started=SPRINT_STARTED)


def arm(env: StartEnv) -> None:
    """A start whose status write is never answered, over a ticket that took it, so the restore
    flow has all three reverts to make."""
    env.prime(sprint=True)
    env.fakes.fail_error(
        "ticketctl",
        12,
        "outcome_unknown",
        "the connection dropped",
        "transition",
        argv_has=START_WRITE,
        first=True,
        outcome_unknown=True,
        retryable=True,
        details={"attempt_id": "a" * 26},
    )
    live(env, assignee=ME, sprints=[sprint(7)])
    revert_plans(env)


def killed(proc: subprocess.CompletedProcess[str]) -> None:
    assert proc.returncode == -signal.SIGKILL, (proc.returncode, proc.stderr[-500:])
    assert "Traceback" not in proc.stderr


def answered(env: StartEnv, command: tuple[str, ...], *has: str) -> list[Any]:
    """The calls of ``command`` that were answered (a call killed before it ran has no answer)."""
    return [
        c
        for c in env.fakes.calls("ticketctl")
        if c.command == command and c.exit is not None and all(h in c.argv for h in has)
    ]


def releases(env: StartEnv) -> list[Any]:
    return [c for c in env.fakes.calls("ticket-queue") if c.command == ("release",)]


# (name, when, tool, command, argv_has, ticket after the crash: status, assignee, sprints)
WINDOWS = [
    ("before-get", "before", "ticketctl", "get", (FIELDS,), ("In Progress", ME, [7])),
    ("after-get", "after", "ticketctl", "get", (FIELDS,), ("In Progress", ME, [7])),
    ("before-status-write", "before", "ticketctl", "transition", REVERT, ("In Progress", ME, [7])),
    ("after-status-write", "after", "ticketctl", "transition", REVERT, ("To Do", ME, [7])),
    ("before-assign-write", "before", "ticketctl", "update", ("--yes",), ("To Do", ME, [7])),
    ("after-assign-write", "after", "ticketctl", "update", ("--yes",), ("To Do", None, [7])),
    (
        "before-sprint-write",
        "before",
        "ticketctl",
        "sprint remove",
        ("--yes",),
        ("To Do", None, [7]),
    ),
    (
        "after-sprint-write",
        "after",
        "ticketctl",
        "sprint remove",
        ("--yes",),
        ("To Do", None, []),
    ),
    ("before-release", "before", "ticket-queue", "release", (), ("To Do", None, [])),
    ("after-release", "after", "ticket-queue", "release", (), ("To Do", None, [])),
]


@pytest.mark.parametrize(
    ("when", "tool", "command", "has", "after"),
    [w[1:] for w in WINDOWS],
    ids=[w[0] for w in WINDOWS],
)
def test_a_later_process_finishes_a_restore_that_was_killed_anywhere(
    env: StartEnv,
    when: str,
    tool: str,
    command: str,
    has: tuple[str, ...],
    after: tuple[str, str | None, list[int]],
) -> None:
    arm(env)
    env.fakes.crash(when, tool, command, argv_has=has, first=True)
    killed(env.child(f"main:{KEY}"))
    row = env.row()
    assert row is not None and row["phase"] == "applying" and row["restore_state"] == "none"
    assert row["started_status"] == "In Progress" and row["run_token"]
    first_status = len(answered(env, ("transition",), *REVERT))
    first_assign = len(answered(env, ("update",), "--yes"))
    first_sprint = len(answered(env, ("sprint", "remove"), "--yes"))
    # the ticket as the killed process left it; nothing is remembered but the store
    env.fakes.reset_rules()
    status, assignee, sprints = after
    live(env, status=status, assignee=assignee, sprints=[sprint(i) for i in sprints])
    revert_plans(env)
    result = restore_direct(env, cause="repair", release=ReleaseMode.PLAIN)
    assert result.state == "done" and result.codes == ()
    row = env.row()
    assert row is not None and row["phase"] == "failed" and row["restore_state"] == "done"
    assert row["cleanup_claim"] == "released" and row["claim"] is None
    # every revert was made exactly once in all, never twice
    assert len(answered(env, ("transition",), *REVERT)) == 1
    assert len(answered(env, ("update",), "--yes")) == 1
    assert len(answered(env, ("sprint", "remove"), "--yes")) == 1
    assert first_status <= 1 and first_assign <= 1 and first_sprint <= 1
    assert 1 <= len(releases(env)) <= 2  # a release lost to the crash is made again, no more
    # the records of the attempts are consistent: every attempt has exactly one outcome, except
    # the one the kill cut off (an attempted record with no outcome)
    records = [r for r in env.audit() if r["action"] == "restore"]
    ids = [r["attempt_id"] for r in records if r["result"] == "attempted"]
    done = [r["attempt_id"] for r in records if r["result"] != "attempted"]
    assert len(set(done)) == len(done) and set(done) <= set(ids) and len(ids) - len(done) <= 1


def test_a_restore_killed_after_the_job_was_canceled_is_finished_by_a_later_process(
    env: StartEnv,
) -> None:
    arm(env)
    job = json.loads(
        (Path(__file__).parent / "fakebin/samples/jobsctl/show/held.json").read_text("utf-8")
    )
    job.update({"id": "jb-aaaaaa22", "unique_key": f"ticket:{WORK_ID}"})
    env.fakes.respond("jobsctl", "show", payload=job, first=True, validate=False)
    env.fakes.crash("after", "jobsctl", "cancel", first=True)
    killed(env.child(f"main:{KEY}"))
    row = env.row()
    assert row is not None and row["phase"] == "applying"
    assert not [
        c for c in env.fakes.calls("ticketctl") if "--to=To Do" in c.argv and "--yes" in c.argv
    ]
    env.fakes.reset_rules()
    live(env, assignee=ME, sprints=[sprint(7)])
    revert_plans(env)
    canceled = job | {"status": "canceled"}
    env.fakes.respond("jobsctl", "show", payload=canceled, first=True, validate=False)
    result = restore_direct(env)
    assert result.state == "done"
    # the job was already canceled: it is not canceled again
    assert len([c for c in env.fakes.calls("jobsctl") if c.command == ("cancel",)]) == 1


def test_a_restore_killed_before_the_job_was_canceled_is_finished_by_a_later_process(
    env: StartEnv,
) -> None:
    arm(env)
    job = json.loads(
        (Path(__file__).parent / "fakebin/samples/jobsctl/show/held.json").read_text("utf-8")
    )
    job.update({"id": "jb-aaaaaa22", "unique_key": f"ticket:{WORK_ID}"})
    env.fakes.respond("jobsctl", "show", payload=job, first=True, validate=False)
    env.fakes.crash("before", "jobsctl", "cancel", first=True)
    killed(env.child(f"main:{KEY}"))
    row = env.row()
    assert row is not None and row["phase"] == "applying" and row["restore_state"] == "none"
    assert not [c for c in env.fakes.calls("jobsctl") if c.command == ("cancel",) and c.exit]
    env.fakes.reset_rules()
    live(env, assignee=ME, sprints=[sprint(7)])
    revert_plans(env)
    env.fakes.respond("jobsctl", "show", payload=job, first=True, validate=False)
    result = restore_direct(env)
    assert result.state == "done" and result.codes == ()
    canceled = [c for c in env.fakes.calls("jobsctl") if c.command == ("cancel",) and c.exit == 0]
    assert len(canceled) == 1  # the one the kill cut off never ran; the rerun made it once
    assert len(answered(env, ("transition",), *REVERT)) == 1


def test_a_restore_killed_by_a_hook_after_the_record_leaves_the_event_for_delivery(
    env: StartEnv,
) -> None:
    """The final transaction committed; the ``post-start-failed`` delivery kills the process.
    The item is finished, the row stays in the outbox, and a repeated restore does nothing."""
    arm(env)
    env.extra_args += ["--hook", "post-start-failed=kill -9 $PPID"]
    proc = env.child(f"main:{KEY}")
    killed(proc)
    row = env.row()
    assert row is not None and row["phase"] == "failed" and row["restore_state"] == "done"
    rows = env.store.conn.execute("SELECT hook, status FROM outbox").fetchall()
    assert rows == [("post-start-failed", "pending")]
    env.fakes.reset_rules()
    before = len(env.fakes.calls())
    assert restore_direct(env).state == "done"
    assert len(env.fakes.calls()) == before  # nothing is called again
