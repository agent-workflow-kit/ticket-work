"""The Repair step of ``sync``: which items it restores, which it leaves alone, how a deferred
restore is counted and escalated, the foreground run whose process is gone, a confirmed launch
record with a held job, and that a second run changes nothing (docs/interface.md, Sync order 3 and
Restore)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.fakes import FakeTools
from tests.jobfix import JOB, add_job_item, job_object, show_doc
from tests.repairfix import (
    OLD,
    YOUNG,
    agent_ran,
    attention_of,
    dead_pid,
    foreground_marker,
    meta,
    no_agent,
    own_pid_and_start,
    run_repair,
    seed_applying,
    stored_agent,
)
from tests.restorefix import live, revert_plans, tool_calls, write_calls
from tests.startfix import INSTANCE, WORK_ID, StartEnv, make_env
from tests.storefix import add_pending
from ticket_work.leases import Leases
from ticket_work.repair import DEFERRAL_LIMIT, DEFERRAL_META
from ticket_work.store import Store


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    return make_env(monkeypatch, fakes, tmp_path)


def released(env: StartEnv) -> list[Any]:
    return env.calls("ticket-queue", "release")


def restored(env: StartEnv) -> None:
    row = env.row()
    assert row is not None
    assert row["phase"] == "failed" and row["restore_state"] == "done"
    assert row["cleanup_claim"] == "released" and row["claim"] is None


def arm(env: StartEnv) -> None:
    """An ``applying`` item whose agent never ran and a live ticket the restore can revert."""
    seed_applying(env)
    live(env)
    revert_plans(env)
    no_agent(env)


def calls_made(env: StartEnv) -> int:
    return len(env.fakes.calls())


# --- applying -----------------------------------------------------------------------------------


def test_an_applying_item_whose_agent_never_ran_is_restored_with_the_repair_cause(
    env: StartEnv,
) -> None:
    arm(env)
    report = run_repair(env)
    assert report.restored == [WORK_ID] and report.errors == []
    restored(env)
    transition = [c for c in write_calls(env) if c.command == ("transition",)]
    assert len(transition) == 1 and "--to=To Do" in transition[0].argv
    assert len(released(env)) == 1 and "--failed" not in released(env)[0].argv  # plain: own crash
    assert env.outbox() == []  # post-start-failed was delivered after the restore
    assert "auto:sync" in {r["actor"] for r in env.audit()}


def test_the_confirmed_start_record_of_a_crashed_confirm_stays_confirmed_and_no_job_is_added(
    env: StartEnv,
) -> None:
    arm(env)
    add_pending(
        env.store,
        WORK_ID,
        "pd-aaaaaaab",
        action="start",
        status="confirmed",
        resolved=OLD,
        event=None,
        rule=None,
        plan_sha256=json.dumps({}),
        details=json.dumps({"unattended": False}),
    )
    env.store.conn.commit()
    report = run_repair(env)
    assert report.restored == [WORK_ID]
    restored(env)
    assert [p["status"] for p in env.pending()] == ["confirmed"]
    assert env.calls("jobsctl", "add") == []  # it only undoes, it never launches


def test_an_item_younger_than_the_orphan_grace_is_left_alone(env: StartEnv) -> None:
    arm(env)
    env.store.conn.execute("UPDATE work_items SET updated = ?", (YOUNG,))
    env.store.conn.commit()
    report = run_repair(env)
    assert report.left == [WORK_ID] and report.restored == []
    row = env.row()
    assert row is not None and row["phase"] == "applying"
    assert write_calls(env) == [] and released(env) == []


def test_an_item_whose_ticket_lease_a_live_process_holds_is_skipped(env: StartEnv) -> None:
    arm(env)
    other = Store.open(INSTANCE)
    try:
        lease = Leases(other).acquire("ticket", WORK_ID, timeout=1)
        try:
            report = run_repair(env)
        finally:
            lease.release()
    finally:
        other.close()
    assert report.busy == [WORK_ID] and report.restored == []
    row = env.row()
    assert row is not None and row["phase"] == "applying"
    assert write_calls(env) == [] and released(env) == []


def test_the_lease_of_a_dead_process_is_taken_over(env: StartEnv) -> None:
    arm(env)
    env.store.conn.execute(
        "INSERT INTO leases(kind, key, pid, pid_start, boot_id, taken_at, generation) "
        "VALUES ('ticket', ?, ?, 'dead', 'boot', 0, 1)",
        (WORK_ID, dead_pid()),
    )
    env.store.conn.commit()
    assert run_repair(env).restored == [WORK_ID]


@pytest.mark.parametrize(
    "phase", ["pending", "working", "in_review", "failed", "stopped", "merged"]
)
def test_no_other_phase_is_touched(env: StartEnv, phase: str) -> None:
    arm(env)
    env.store.conn.execute("UPDATE work_items SET phase = ?", (phase,))
    env.store.conn.commit()
    report = run_repair(env)
    assert report.restored == [] and report.errors == []
    assert write_calls(env) == [] and released(env) == []


def test_an_agent_that_ran_is_never_restored_and_the_item_shows_why(env: StartEnv) -> None:
    seed_applying(env, agent=json.dumps(stored_agent()))
    live(env)
    revert_plans(env)
    agent_ran(env)
    report = run_repair(env)
    assert report.restored == [] and report.left == [WORK_ID]
    row = env.row()
    assert row is not None and row["phase"] == "applying"
    assert write_calls(env) == [] and released(env) == []
    assert attention_of(env) == {"sync_failed": {"step": "repair", "code": "agent_ran"}}


def test_an_undecidable_agent_state_leaves_the_item_alone(env: StartEnv) -> None:
    seed_applying(env)
    live(env)
    revert_plans(env)
    env.fakes.fail_error("agent-spawn", 12, "internal", "x", "list", first=True, validate=False)
    report = run_repair(env)
    assert report.restored == [] and report.left == [WORK_ID]
    assert write_calls(env) == [] and released(env) == []
    assert attention_of(env) == {"sync_failed": {"step": "repair", "code": "agent_unknown"}}


def test_a_stored_agent_that_never_ran_is_restored(env: StartEnv) -> None:
    seed_applying(env, agent=json.dumps(stored_agent()))
    live(env)
    revert_plans(env)
    env.fakes.respond("agent-spawn", "show", payload=show_doc(), validate=False)
    assert run_repair(env).restored == [WORK_ID]
    restored(env)


def test_a_second_run_over_a_repaired_store_changes_nothing(env: StartEnv) -> None:
    arm(env)
    run_repair(env)
    before = calls_made(env)
    snapshot = env.row()
    report = run_repair(env)
    assert report.restored == [] and report.errors == [] and report.left == []
    assert calls_made(env) == before  # not one more call to any sibling
    assert env.row() == snapshot


# --- deferrals ----------------------------------------------------------------------------------


def defer(env: StartEnv) -> None:
    """The live ticket cannot be read now: the restore defers (D-39)."""
    env.fakes.fail_error("ticketctl", 12, "timeout", "slow", "get", first=True, retryable=True)


def test_deferrals_are_counted_and_become_visible_at_the_limit(env: StartEnv) -> None:
    arm(env)
    defer(env)
    name = DEFERRAL_META + WORK_ID
    for count in range(1, DEFERRAL_LIMIT):
        report = run_repair(env)
        assert report.deferred == [WORK_ID] and report.escalated == []
        assert meta(env, name) == str(count) and attention_of(env) == {}
    report = run_repair(env)
    assert report.escalated == [WORK_ID]
    assert attention_of(env) == {"sync_failed": {"step": "repair", "code": "restore_deferred"}}
    row = env.row()
    assert row is not None and row["phase"] == "applying" and row["cleanup_claim"] == "held"
    assert released(env) == []  # nothing was released by a deferral
    # a further deferral changes nothing visible (the mark is set once)
    run_repair(env)
    assert [h for h, _ in env.outbox() if h == "post-attention"] == []  # delivered, not left over


def test_the_mark_and_the_count_go_when_the_restore_finally_ends(env: StartEnv) -> None:
    arm(env)
    defer(env)
    for _ in range(DEFERRAL_LIMIT):
        run_repair(env)
    assert attention_of(env) != {}
    env.fakes.reset_rules()
    live(env)
    revert_plans(env)
    no_agent(env)
    assert run_repair(env).restored == [WORK_ID]
    restored(env)
    assert meta(env, DEFERRAL_META + WORK_ID) is None
    assert "sync_failed" not in attention_of(env)


def test_a_deferred_item_is_retried_on_every_run(env: StartEnv) -> None:
    arm(env)
    defer(env)
    run_repair(env)
    run_repair(env)
    assert len(tool_calls(env, "ticketctl")) >= 2  # each run read the ticket again


# --- a foreground run whose process is gone -----------------------------------------------------


def foreground(env: StartEnv, marker: dict[str, Any], **fields: Any) -> None:
    seed_applying(
        env,
        phase="starting",
        job=marker,
        updated=YOUNG,  # no grace applies: the process is the proof
        **fields,
    )
    live(env)
    revert_plans(env)


def test_a_foreground_item_with_a_dead_pid_is_restored(env: StartEnv) -> None:
    foreground(env, foreground_marker(dead_pid(), "12345"))
    no_agent(env)
    assert run_repair(env).restored == [WORK_ID]
    restored(env)


def test_a_foreground_item_whose_pid_was_reused_is_restored(env: StartEnv) -> None:
    pid, _ = own_pid_and_start(env)
    foreground(env, foreground_marker(pid, "not-the-start-time"))
    no_agent(env)
    assert run_repair(env).restored == [WORK_ID]


def test_a_foreground_item_whose_process_is_alive_is_left_alone(env: StartEnv) -> None:
    pid, start = own_pid_and_start(env)
    foreground(env, foreground_marker(pid, start))
    no_agent(env)
    report = run_repair(env)
    assert report.restored == [] and report.left == [WORK_ID]
    assert write_calls(env) == [] and released(env) == []
    row = env.row()
    assert row is not None and row["phase"] == "starting"


@pytest.mark.parametrize(
    "marker",
    [
        {"id": None, "foreground": True, "status": "running"},
        {"id": None, "foreground": True, "pid": "7", "pid_start": "1"},
        {"id": None, "foreground": True, "pid": True, "pid_start": "1"},
        {"id": None, "foreground": True, "pid": -3, "pid_start": "1"},
        {"id": None, "foreground": True, "pid": 4_000_000_000, "pid_start": 5},
    ],
)
def test_a_marker_that_names_no_process_is_left_alone(
    env: StartEnv, marker: dict[str, Any]
) -> None:
    foreground(env, marker)
    no_agent(env)
    report = run_repair(env)
    assert report.restored == [] and write_calls(env) == [] and released(env) == []


def test_a_dead_foreground_run_whose_agent_ran_is_not_restored(env: StartEnv) -> None:
    foreground(env, foreground_marker(dead_pid(), "1"), agent=json.dumps(stored_agent()))
    agent_ran(env)
    report = run_repair(env)
    assert report.restored == [] and report.left == [WORK_ID]
    assert write_calls(env) == [] and released(env) == []
    row = env.row()
    assert row is not None and row["phase"] == "starting"


def test_a_dead_foreground_run_with_an_unreadable_agent_state_is_not_restored(
    env: StartEnv,
) -> None:
    foreground(env, foreground_marker(dead_pid(), "1"))
    env.fakes.fail_error("agent-spawn", 12, "internal", "x", "list", first=True, validate=False)
    report = run_repair(env)
    assert report.restored == [] and write_calls(env) == [] and released(env) == []


def test_a_queue_job_item_in_starting_is_not_a_foreground_item(env: StartEnv) -> None:
    add_job_item(env)  # job id JOB, no foreground marker
    live(env)
    revert_plans(env)
    no_agent(env)
    report = run_repair(env)
    assert report.restored == [] and report.left == []
    assert write_calls(env) == []


# --- a confirmed launch record and a held job ---------------------------------------------------


def confirmed_launch(env: StartEnv, *, attempt: int = 2, **details: Any) -> None:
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
        details=json.dumps({"job_id": JOB, "attempt": attempt, **details}),
    )
    with env.store.transaction() as conn:
        from ticket_work import attention_store

        attention_store.set_attention(
            conn, WORK_ID, "job_held", "launch_escalated", actor="auto:t", state_dir=env.state_dir
        )
    held(env)


def held(env: StartEnv, *, status: str = "held", attempt: int = 2) -> None:
    env.fakes.respond(
        "jobsctl",
        "show",
        payload=job_object(status, attempt=attempt),
        first=True,
        validate=False,
    )
    env.fakes.respond(
        "jobsctl", "retry", payload=job_object("queued", attempt=attempt + 1), validate=False
    )


def retries(env: StartEnv) -> list[Any]:
    return env.calls("jobsctl", "retry")


def test_a_held_job_with_a_confirmed_record_is_retried_with_the_recorded_attempt(
    env: StartEnv,
) -> None:
    confirmed_launch(env)
    report = run_repair(env)
    assert report.retried == [WORK_ID] and report.errors == []
    (retry,) = retries(env)
    assert retry.argv[:4] == ("retry", JOB, "--attempt", "2")
    for forbidden in ("--yes", "--force", "--override-escalation"):
        assert forbidden not in retry.argv
    assert "job_held" not in attention_of(env)
    assert [r["result"] for r in env.audit() if r["action"] == "pending_confirm"] == [
        "attempted",
        "ok",
    ]


def test_a_second_run_does_not_retry_again(env: StartEnv) -> None:
    confirmed_launch(env)
    run_repair(env)
    held(env, status="queued", attempt=3)  # the job moved on after the retry
    run_repair(env)
    assert len(retries(env)) == 1


@pytest.mark.parametrize(
    ("status", "attempt"), [("queued", 2), ("running", 2), ("held", 3), ("failed", 2), ("held", 1)]
)
def test_a_job_not_held_at_the_recorded_attempt_is_not_retried(
    env: StartEnv, status: str, attempt: int
) -> None:
    confirmed_launch(env)
    held(env, status=status, attempt=attempt)
    run_repair(env)
    assert retries(env) == []


def test_a_consumed_record_is_not_retried(env: StartEnv) -> None:
    confirmed_launch(env, consumed=True)
    run_repair(env)
    assert retries(env) == []


def test_a_record_of_another_job_is_not_retried(env: StartEnv) -> None:
    confirmed_launch(env, job_id="jb-bbbbbbbb")
    run_repair(env)
    assert retries(env) == []


def test_a_record_without_an_attempt_is_not_retried(env: StartEnv) -> None:
    confirmed_launch(env)
    env.store.conn.execute(
        "UPDATE pending SET details = ?", (json.dumps({"job_id": JOB, "attempt": "2"}),)
    )
    env.store.conn.commit()
    run_repair(env)
    assert retries(env) == []


def test_a_newer_open_launch_record_decides_instead(env: StartEnv) -> None:
    confirmed_launch(env)
    add_pending(
        env.store,
        WORK_ID,
        "pd-aaaaaaad",
        action="launch",
        status="open",
        event=None,
        rule=None,
        escalated_by="pre-launch",
        plan_sha256=json.dumps({}),
        details=json.dumps({"job_id": JOB}),
    )
    env.store.conn.commit()
    run_repair(env)
    assert retries(env) == []


def test_a_job_without_the_owner_label_is_not_retried(env: StartEnv) -> None:
    confirmed_launch(env)
    env.fakes.respond(
        "jobsctl",
        "show",
        payload=job_object("held", attempt=2, labels=["ticket=DEMO-2"]),
        first=True,
        validate=False,
    )
    run_repair(env)
    assert retries(env) == []


def test_a_refused_retry_is_reported_and_leaves_record_and_attention(env: StartEnv) -> None:
    confirmed_launch(env)
    env.fakes.fail_error(
        "jobsctl", 20, "refused", "stale", "retry", first=True, validate=False, reason="stale"
    )
    report = run_repair(env)
    assert report.retried == [] and [e["code"] for e in report.errors] == ["retry_failed"]
    assert [p["status"] for p in env.pending()] == ["confirmed"]
    assert "job_held" in attention_of(env)


def test_an_unreadable_job_is_reported_not_retried(env: StartEnv) -> None:
    confirmed_launch(env)
    env.fakes.fail_error("jobsctl", 12, "internal", "x", "show", first=True, validate=False)
    report = run_repair(env)
    assert retries(env) == [] and [e["code"] for e in report.errors] == ["job_unreadable"]


def test_the_item_is_left_alone_when_it_has_no_stored_job_id(env: StartEnv) -> None:
    confirmed_launch(env)
    env.store.conn.execute("UPDATE work_items SET job = NULL")
    env.store.conn.commit()
    run_repair(env)
    assert retries(env) == []
