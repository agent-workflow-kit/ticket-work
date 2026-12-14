"""Crash windows of the Repair step, as process tests: the step runs in a child process that a fault
kills (SIGKILL) just before or after one call to a sibling, and a later run finishes the job. Each
window must converge to one end state without repeating a revert that landed, and a run over the
converged store must change nothing (docs/interface.md, Sync order 3; Restore)."""

from __future__ import annotations

import json
import signal
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.claimfix import claim_answer
from tests.fakes import FakeTools
from tests.jobfix import JOB, add_job_item, child_cli, job_object
from tests.repairfix import (
    OLD,
    YOUNG,
    attention_of,
    dead_pid,
    foreground_marker,
    meta,
    no_agent,
    repair_child,
    retried_answer,
    run_repair,
    seed_applying,
)
from tests.restorefix import FIELDS, live, revert_plans
from tests.startfix import KEY, ME, NOW, WORK_ID, StartEnv, make_env
from tests.storefix import add_pending
from ticket_work import attention_store, workstore

REVERT = ("--yes", "--to=To Do")


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    return make_env(monkeypatch, fakes, tmp_path)


def arm(env: StartEnv) -> None:
    seed_applying(env)
    live(env)
    revert_plans(env)
    no_agent(env)


def killed(proc: subprocess.CompletedProcess[str]) -> None:
    assert proc.returncode == -signal.SIGKILL, (proc.returncode, proc.stderr[-500:])
    assert "finished" not in proc.stdout and "Traceback" not in proc.stderr


def answered(env: StartEnv, tool: str, command: tuple[str, ...], *has: str) -> list[Any]:
    return [
        c
        for c in env.fakes.calls(tool)
        if c.command == command and c.exit is not None and all(h in c.argv for h in has)
    ]


# (name, when, tool, command, argv_has, ticket after the crash: status, assignee)
WINDOWS = [
    ("before-adoption", "before", "agent-spawn", "list", (), ("In Progress", ME)),
    ("after-adoption", "after", "agent-spawn", "list", (), ("In Progress", ME)),
    ("before-get", "before", "ticketctl", "get", (FIELDS,), ("In Progress", ME)),
    ("after-get", "after", "ticketctl", "get", (FIELDS,), ("In Progress", ME)),
    ("before-status-write", "before", "ticketctl", "transition", REVERT, ("In Progress", ME)),
    ("after-status-write", "after", "ticketctl", "transition", REVERT, ("To Do", ME)),
    ("before-assign-write", "before", "ticketctl", "update", ("--yes",), ("To Do", ME)),
    ("after-assign-write", "after", "ticketctl", "update", ("--yes",), ("To Do", None)),
    ("before-release", "before", "ticket-queue", "release", (), ("To Do", None)),
    ("after-release", "after", "ticket-queue", "release", (), ("To Do", None)),
]


@pytest.mark.parametrize(
    ("when", "tool", "command", "has", "after"),
    [w[1:] for w in WINDOWS],
    ids=[w[0] for w in WINDOWS],
)
def test_a_later_run_finishes_a_repair_that_was_killed_anywhere(
    env: StartEnv,
    when: str,
    tool: str,
    command: str,
    has: tuple[str, ...],
    after: tuple[str, str | None],
) -> None:
    arm(env)
    env.fakes.crash(when, tool, command, argv_has=has, first=True)
    killed(repair_child(env, NOW.isoformat()))
    row = env.row()
    assert row is not None and row["phase"] == "applying" and row["restore_state"] == "none"
    first_status = len(answered(env, "ticketctl", ("transition",), *REVERT))
    first_assign = len(answered(env, "ticketctl", ("update",), "--yes"))
    # the ticket as the killed process left it
    env.fakes.reset_rules()
    status, assignee = after
    live(env, status=status, assignee=assignee)
    revert_plans(env)
    no_agent(env)
    report = run_repair(env)
    assert report.errors == [] and report.restored == [WORK_ID]
    row = env.row()
    assert row is not None and row["phase"] == "failed" and row["restore_state"] == "done"
    assert row["cleanup_claim"] == "released" and row["claim"] is None
    # every revert was made exactly once in all, never twice
    assert len(answered(env, "ticketctl", ("transition",), *REVERT)) == 1
    assert len(answered(env, "ticketctl", ("update",), "--yes")) == 1
    assert first_status <= 1 and first_assign <= 1
    releases = [c for c in env.fakes.calls("ticket-queue") if c.command == ("release",)]
    assert 1 <= len(releases) <= 2  # a release lost to the crash is made again, no more
    # a further run changes nothing
    before = len(env.fakes.calls())
    again = run_repair(env)
    assert again.restored == [] and again.errors == [] and len(env.fakes.calls()) == before


def test_a_repair_killed_by_a_hook_after_the_record_leaves_the_event_for_delivery(
    env: StartEnv,
) -> None:
    """The final transaction committed; the ``post-start-failed`` delivery kills the process. The
    item is finished, the row stays in the outbox, and a repeated run does nothing."""
    arm(env)
    # the child reads the hook from the configuration file
    cfg = Path(env.cfg)
    cfg.write_text(
        cfg.read_text(encoding="utf-8")
        + 'hooks:\n  post-start-failed:\n    - {cmd: "kill -9 $PPID", timeout: 30}\n',
        encoding="utf-8",
    )
    killed(repair_child(env, NOW.isoformat()))
    row = env.row()
    assert row is not None and row["phase"] == "failed" and row["restore_state"] == "done"
    rows = env.store.conn.execute("SELECT hook, status FROM outbox").fetchall()
    assert rows == [("post-start-failed", "pending")]
    before = len(env.fakes.calls())
    assert run_repair(env).restored == []
    assert len(env.fakes.calls()) == before


def test_a_repair_killed_after_a_deferral_was_counted_keeps_counting(env: StartEnv) -> None:
    from tests.repairfix import meta
    from ticket_work.repair import DEFERRAL_META

    arm(env)
    env.fakes.fail_error("ticketctl", 12, "timeout", "slow", "get", first=True, retryable=True)
    run_repair(env)
    assert meta(env, DEFERRAL_META + WORK_ID) == "1"
    env.fakes.crash("after", "ticketctl", "get", first=True)
    killed(repair_child(env, NOW.isoformat()))
    assert meta(env, DEFERRAL_META + WORK_ID) == "1"  # the killed run counted nothing
    env.fakes.reset_rules()
    arm_calls(env)
    run_repair(env)
    assert meta(env, DEFERRAL_META + WORK_ID) is None


def renewable(env: StartEnv) -> None:
    env.fakes.respond(
        "ticket-queue", "claim", payload=claim_answer(KEY, holder=env.holder, renewed=True)
    )


def arm_calls(env: StartEnv) -> None:
    live(env)
    revert_plans(env)
    no_agent(env)


def test_a_foreground_repair_killed_after_the_status_write_is_finished_by_a_later_run(
    env: StartEnv,
) -> None:
    """The PID-gone path: the marker's process is dead, the agent never ran, the revert is cut in
    two by a kill; the next run finishes it without repeating the write that landed."""
    seed_applying(env, phase="starting", job=foreground_marker(dead_pid(), "1"), updated=YOUNG)
    live(env)
    revert_plans(env)
    no_agent(env)
    env.fakes.crash("after", "ticketctl", "transition", argv_has=REVERT, first=True)
    killed(repair_child(env, NOW.isoformat()))
    row = env.row()
    assert row is not None and row["phase"] == "starting" and row["restore_state"] == "none"
    env.fakes.reset_rules()
    live(env, status="To Do")
    revert_plans(env)
    no_agent(env)
    report = run_repair(env)
    assert report.errors == [] and report.restored == [WORK_ID]
    row = env.row()
    assert row is not None and row["phase"] == "failed" and row["restore_state"] == "done"
    assert len(answered(env, "ticketctl", ("transition",), *REVERT)) == 1
    before = len(env.fakes.calls())
    assert run_repair(env).restored == [] and len(env.fakes.calls()) == before


# --- the transactions of Repair itself: a kill inside one leaves the store as it was ------------

KILL_IN_ATTENTION = """
import os, signal, sys
from ticket_work import attention_store
original = attention_store.{name}
def wrapped(*args, **kwargs):
    out = original(*args, **kwargs)
    if sys._getframe(1).f_code.co_name == {caller!r}:
        os.kill(os.getpid(), signal.SIGKILL)  # inside the transaction: nothing is committed
    return out
attention_store.{name} = wrapped
"""


def test_a_repair_killed_inside_the_mark_transaction_sets_it_at_the_next_run(env: StartEnv) -> None:
    seed_applying(env)
    live(env)
    revert_plans(env)
    env.fakes.fail_error("agent-spawn", 12, "internal", "x", "list", first=True, validate=False)
    killed(
        repair_child(
            env,
            NOW.isoformat(),
            prelude=KILL_IN_ATTENTION.format(name="set_attention", caller="_mark"),
        )
    )
    assert attention_of(env) == {}
    run_repair(env)
    assert attention_of(env) == {"sync_failed": {"step": "repair", "code": "agent_unknown"}}
    before = len(env.fakes.calls())
    run_repair(env)  # the mark is set again with the same detail: no new hook rows, no more calls
    assert attention_of(env) == {"sync_failed": {"step": "repair", "code": "agent_unknown"}}
    assert len(env.fakes.calls()) > before  # the item is still due (the agent is asked again)


def test_a_repair_killed_inside_the_deferral_transaction_counts_it_again(env: StartEnv) -> None:
    from ticket_work.repair import DEFERRAL_META

    arm(env)
    env.fakes.fail_error("ticketctl", 12, "timeout", "slow", "get", first=True, retryable=True)
    run_repair(env)
    run_repair(env)
    assert meta(env, DEFERRAL_META + WORK_ID) == "2"
    killed(
        repair_child(
            env,
            NOW.isoformat(),
            prelude=KILL_IN_ATTENTION.format(name="set_attention", caller="_deferred"),
        )
    )
    assert meta(env, DEFERRAL_META + WORK_ID) == "2" and attention_of(env) == {}  # rolled back
    run_repair(env)
    assert meta(env, DEFERRAL_META + WORK_ID) == "3"
    assert attention_of(env) == {"sync_failed": {"step": "repair", "code": "restore_deferred"}}


def test_a_repair_killed_inside_the_settled_transaction_is_swept_by_the_next_run(
    env: StartEnv,
) -> None:
    from ticket_work.repair import DEFERRAL_LIMIT, DEFERRAL_META

    arm(env)
    env.fakes.fail_error("ticketctl", 12, "timeout", "slow", "get", first=True, retryable=True)
    for _ in range(DEFERRAL_LIMIT):
        run_repair(env)
    assert attention_of(env) != {}
    env.fakes.reset_rules()
    arm_calls(env)
    killed(
        repair_child(
            env,
            NOW.isoformat(),
            prelude=KILL_IN_ATTENTION.format(name="clear_attention", caller="_clear_marks"),
        )
    )
    row = env.row()
    assert row is not None and row["phase"] == "failed"  # the restore landed
    assert meta(env, DEFERRAL_META + WORK_ID) is not None  # the cleanup did not
    report = run_repair(env)
    assert report.errors == [] and report.restored == []
    assert meta(env, DEFERRAL_META + WORK_ID) is None
    assert "sync_failed" not in attention_of(env)
    before = len(env.fakes.calls())
    assert run_repair(env).errors == [] and len(env.fakes.calls()) == before


# --- a confirmed launch record whose retry never ran ---------------------------------------------


def test_a_confirm_killed_before_the_retry_is_finished_by_the_repair_step(env: StartEnv) -> None:
    """The real crash of ``confirm``: the record is ``confirmed``, ``jobsctl retry`` never ran."""
    from datetime import timedelta

    add_job_item(env)
    with env.store.transaction() as conn:
        pid = workstore.insert_pending(
            conn,
            WORK_ID,
            action="launch",
            actor="human:t",
            summary="Launch for DEMO-2 needs a decision",
            # the frozen test clock is not the child's real one (see tests/test_launch_pending.py)
            expires_in=timedelta(days=3650),
            plan_sha256={},
            launch_sha256="a" * 64,
            details={"job_id": JOB, "reason": "launch_escalated"},
            escalated_by="pre-launch",
        )
        attention_store.set_attention(
            conn, WORK_ID, "job_held", "launch_escalated", actor="auto:t", state_dir=env.state_dir
        )
    held = job_object("held", attempt=2)
    env.fakes.respond("jobsctl", "show", payload=held, first=True, validate=False)
    env.fakes.respond("ticketctl", "whoami", sample="whoami/provider")
    env.fakes.crash("before", "jobsctl", "retry", first=True)
    child = child_cli(env, "confirm", "--yes", pid, actor="human:t")
    try:
        assert child.wait(timeout=60) == -signal.SIGKILL
    finally:
        for stream in (child.stdout, child.stderr):
            if stream is not None:
                stream.close()
    assert [p["status"] for p in env.pending()] == ["confirmed"]
    env.fakes.respond("jobsctl", "retry", payload=retried_answer(3), first=True)
    renewable(env)
    report = run_repair(env)
    assert report.retried == [WORK_ID] and report.errors == []
    retries = [c for c in env.fakes.calls("jobsctl") if c.command == ("retry",) and c.exit == 0]
    assert len(retries) == 1 and retries[0].argv[:4] == ("retry", JOB, "--attempt", "2")
    assert "job_held" not in attention_of(env)
    # the job now runs at attempt 3: a further run neither retries nor changes anything
    env.fakes.respond(
        "jobsctl", "show", payload=job_object("running", attempt=3), first=True, validate=False
    )
    run_repair(env)
    # the killed confirm's call (no answer) and the repair's own: no third one
    assert len([c for c in env.fakes.calls("jobsctl") if c.command == ("retry",)]) == 2


def test_a_repair_killed_during_the_retry_never_retries_a_stale_attempt(env: StartEnv) -> None:
    """The retry was sent and the process died before it stored anything: the job moved on to
    the next attempt, so the next run (which sees it held again at another attempt, or running)
    does not repeat the retry."""
    add_job_item(env)
    add_pending(
        env.store,
        WORK_ID,
        "pd-aaaaaaac",
        action="launch",
        status="confirmed",
        resolved=OLD,
        event=None,
        rule=None,
        escalated_by="pre-launch",
        plan_sha256=json.dumps({}),
        details=json.dumps({"job_id": JOB, "attempt": 2}),
    )
    env.store.conn.commit()
    env.fakes.respond("jobsctl", "show", payload=job_object("held", attempt=2), validate=False)
    renewable(env)
    env.fakes.crash("after", "jobsctl", "retry", first=True)
    killed(repair_child(env, NOW.isoformat()))
    env.fakes.reset_rules()
    env.fakes.respond("jobsctl", "show", payload=job_object("queued", attempt=3), validate=False)
    report = run_repair(env)
    assert report.retried == [] and report.errors == []
    assert len([c for c in env.fakes.calls("jobsctl") if c.command == ("retry",)]) == 1


# --- the orphan sweep: a keyless claim (next --claim) that no item holds ---------------------


def test_a_claim_taken_by_next_and_never_stored_is_released_by_the_orphan_sweep(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    """A signal or a SIGKILL between ``next --claim`` and the stored item leaves a claim with no
    key to retry by: only the sweep of the claims step (Sync order 4) releases it, once it is older
    than ``claim.orphan_after`` and its ticket lease is free. Repair does not touch it."""
    from tests.claimfix import entry, listing
    from tests.claimfix import make_env as claim_env
    from tests.test_claims_crash import killed as claim_killed
    from tests.test_claims_crash import run_child
    from ticket_work.claims import run_step

    cenv = claim_env(monkeypatch, fakes, tmp_path)
    cenv.fakes.crash("after", "ticket-queue", "next", nth=1)
    claim_killed(*run_child(cenv, tmp_path, "claims.next_claim()"))
    old = entry("AB-1", holder=cenv.holder, renewed_ago=60 + 16 * 60)
    for nth in (1, 2):  # the listing, then the read again under the lease
        cenv.fakes.respond("ticket-queue", "claims", payload=listing(old), nth=nth)
    report = run_step(cenv.store, cenv.leases, cenv.claims)
    assert report.released == 1 and len(cenv.calls("release")) == 1
