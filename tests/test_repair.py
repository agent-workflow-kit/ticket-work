"""The Repair step of ``sync``: which items it restores, which it leaves alone, how a deferred
restore is counted and escalated, the foreground run whose process is gone, a confirmed launch
record with a held job, and that a second run changes nothing (docs/interface.md, Sync order 3 and
Restore)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from tests.claimfix import claim_answer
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
    retried_answer,
    run_repair,
    seed_applying,
    stored_agent,
)
from tests.restorefix import live, revert_plans, tool_calls, write_calls
from tests.startfix import INSTANCE, KEY, WORK_ID, StartEnv, make_env
from tests.storefix import add_pending
from ticket_work import attention_store, repair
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


def stale_deferral(env: StartEnv, *, phase: str) -> None:
    arm(env)
    env.store.conn.execute("UPDATE work_items SET phase = ?", (phase,))
    env.store.conn.execute(
        "INSERT INTO meta(key, value) VALUES (?, '2')", (DEFERRAL_META + WORK_ID,)
    )
    env.store.conn.commit()


@pytest.mark.parametrize("phase", ["failed", "stopped", "working", "merged"])
def test_a_deferral_count_of_an_item_that_left_applying_is_swept(env: StartEnv, phase: str) -> None:
    stale_deferral(env, phase=phase)
    run_repair(env)
    assert meta(env, DEFERRAL_META + WORK_ID) is None


def test_a_run_for_one_item_takes_no_sweep(env: StartEnv) -> None:
    stale_deferral(env, phase="failed")
    run_repair(env, WORK_ID)  # ``sync KEY``: the sweep belongs to no item
    assert meta(env, DEFERRAL_META + WORK_ID) == "2"
    run_repair(env)
    assert meta(env, DEFERRAL_META + WORK_ID) is None


def test_a_deferral_count_of_a_missing_item_is_swept(env: StartEnv) -> None:
    env.store.conn.execute(
        "INSERT INTO meta(key, value) VALUES (?, '2')", (DEFERRAL_META + "s:GONE-1",)
    )
    env.store.conn.commit()
    run_repair(env)
    assert meta(env, DEFERRAL_META + "s:GONE-1") is None


def test_the_deferral_count_of_an_item_that_is_still_applying_is_kept(env: StartEnv) -> None:
    arm(env)
    env.store.conn.execute("UPDATE work_items SET updated = ?", (YOUNG,))
    env.store.conn.execute(
        "INSERT INTO meta(key, value) VALUES (?, '2')", (DEFERRAL_META + WORK_ID,)
    )
    env.store.conn.commit()
    run_repair(env)
    assert meta(env, DEFERRAL_META + WORK_ID) == "2"


def test_a_repair_mark_of_an_item_that_is_no_longer_applying_is_swept(env: StartEnv) -> None:
    stale_deferral(env, phase="failed")
    with env.store.transaction() as conn:
        attention_store.set_attention(
            conn,
            WORK_ID,
            "sync_failed",
            {"step": "repair", "code": "agent_unknown"},
            actor="auto:t",
            state_dir=env.state_dir,
        )
    run_repair(env)
    assert "sync_failed" not in attention_of(env)


def test_the_sweep_leaves_the_mark_of_another_step_alone(env: StartEnv) -> None:
    stale_deferral(env, phase="failed")
    other = {"step": "jobs", "code": "job_unreadable"}
    with env.store.transaction() as conn:
        attention_store.set_attention(
            conn, WORK_ID, "sync_failed", other, actor="auto:t", state_dir=env.state_dir
        )
    run_repair(env)
    assert attention_of(env) == {"sync_failed": other}


# --- a restore that failed, a mark that must go, an item that blows up ------------------------


def test_a_restore_that_failed_is_reported_as_failed_not_restored(env: StartEnv) -> None:
    from tests.jobfix import RecordingRestorer

    arm(env)
    restorer = RecordingRestorer("failed")
    report = run_repair(env, restorer=restorer)
    assert report.failed == [WORK_ID] and report.restored == []
    assert [r.cause for r in restorer.requests] == ["repair"]
    assert meta(env, DEFERRAL_META + WORK_ID) is None  # the restore ended: nothing to count


def test_an_agent_unknown_mark_does_not_survive_the_restore_of_a_later_run(
    env: StartEnv,
) -> None:
    seed_applying(env)
    live(env)
    revert_plans(env)
    env.fakes.fail_error("agent-spawn", 12, "internal", "x", "list", first=True, validate=False)
    run_repair(env)
    assert attention_of(env) == {"sync_failed": {"step": "repair", "code": "agent_unknown"}}
    env.fakes.reset_rules()
    live(env)
    revert_plans(env)
    no_agent(env)
    assert run_repair(env).restored == [WORK_ID]
    restored(env)
    assert "sync_failed" not in attention_of(env)


def test_an_agent_ran_mark_is_cleared_when_the_restore_ends(env: StartEnv) -> None:
    seed_applying(env, agent=json.dumps(stored_agent()))
    live(env)
    revert_plans(env)
    agent_ran(env)
    run_repair(env)
    assert attention_of(env) == {"sync_failed": {"step": "repair", "code": "agent_ran"}}
    env.fakes.reset_rules()
    live(env)
    revert_plans(env)
    env.fakes.respond("agent-spawn", "show", payload=show_doc())
    assert run_repair(env).restored == [WORK_ID]
    assert "sync_failed" not in attention_of(env)


def test_a_restore_that_ends_leaves_an_unrelated_sync_failed_alone(env: StartEnv) -> None:
    arm(env)
    other = {"step": "jobs", "code": "job_unreadable"}
    with env.store.transaction() as conn:
        attention_store.set_attention(
            conn, WORK_ID, "sync_failed", other, actor="auto:t", state_dir=env.state_dir
        )
        conn.execute("UPDATE work_items SET updated = ?", (OLD,))  # still due
    assert run_repair(env).restored == [WORK_ID]
    assert attention_of(env).get("sync_failed") == other


def test_an_item_that_raises_does_not_stop_the_others(
    env: StartEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    arm(env)
    env.store.conn.execute(
        "INSERT INTO work_items SELECT 'other:DEMO-2', 'other', key, requested_keys, board, "
        "title, phase, repo, branch, base, claim, previous, intent, start_assignee, "
        "started_status, last_written_status, run_started_at, steps, job, agent, attention, "
        "cleanup_teardown, cleanup_claim, restore_state, last_report, last_artifact, "
        "rejected_claims, merge_wait, settings, run_token, pending_answer, store_id, created, "
        "updated, plan_sha256, launch_sha256 FROM work_items WHERE id = ?",
        (WORK_ID,),
    )
    env.store.conn.commit()
    real = repair.agent_state

    def explode(gateway: Any, item: Any, agent_id: Any) -> str:
        if item["id"] == "other:DEMO-2":
            raise KeyError("boom")
        return real(gateway, item, agent_id)

    monkeypatch.setattr(repair, "agent_state", explode)
    report = run_repair(env)
    assert report.restored == [WORK_ID]
    assert [(e["work_id"], e["code"]) for e in report.errors] == [("other:DEMO-2", "repair_failed")]
    assert "boom" not in json.dumps(report.errors)
    other_row = env.store.conn.execute(
        "SELECT phase FROM work_items WHERE id = 'other:DEMO-2'"
    ).fetchone()
    assert other_row[0] == "applying"
    with Leases(env.store).acquire("ticket", "other:DEMO-2", timeout=0):  # the lease was released
        pass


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
    assert attention_of(env) == {}  # the Jobs step of sync owns the attention of a dead run


def test_a_dead_foreground_run_with_an_unreadable_agent_state_is_not_restored(
    env: StartEnv,
) -> None:
    foreground(env, foreground_marker(dead_pid(), "1"))
    env.fakes.fail_error("agent-spawn", 12, "internal", "x", "list", first=True, validate=False)
    report = run_repair(env)
    assert report.restored == [] and write_calls(env) == [] and released(env) == []
    assert report.left == [WORK_ID] and attention_of(env) == {}


def test_a_marker_without_a_start_time_and_a_live_pid_is_left_alone(env: StartEnv) -> None:
    pid, _ = own_pid_and_start(env)
    foreground(env, foreground_marker(pid, None))
    no_agent(env)
    report = run_repair(env)
    assert report.restored == [] and report.left == [WORK_ID]
    assert write_calls(env) == [] and released(env) == []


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
    renewable(env)


def renewable(env: StartEnv) -> None:
    """The claim of the item is ours and the renewal answers."""
    env.fakes.respond(
        "ticket-queue", "claim", payload=claim_answer(KEY, holder=env.holder, renewed=True)
    )


def held(env: StartEnv, *, status: str = "held", attempt: Any = 2) -> None:
    env.fakes.respond(
        "jobsctl",
        "show",
        payload=job_object(status, attempt=attempt),
        first=True,
        validate=False,
    )
    env.fakes.respond("jobsctl", "retry", payload=retried_answer(3))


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


@pytest.mark.parametrize("attempt", [True, "2"], ids=["bool", "string"])
def test_a_record_whose_attempt_is_not_an_integer_is_not_retried_even_if_the_job_agrees(
    env: StartEnv, attempt: Any
) -> None:
    confirmed_launch(env, attempt=attempt)
    held(env, attempt=attempt)  # the job reports the very same (non-integer) attempt
    report = run_repair(env)
    assert retries(env) == [] and report.retried == []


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


def test_a_retry_jobsctl_refuses_is_reported_and_leaves_record_and_attention(
    env: StartEnv,
) -> None:
    """``attempt_mismatch``: the recorded attempt is above the job's last one."""
    confirmed_launch(env)
    env.fakes.fail_error(
        "jobsctl",
        20,
        "refused",
        "attempt",
        "retry",
        first=True,
        validate=False,
        reason="attempt_mismatch",
    )
    report = run_repair(env)
    assert report.retried == [] and [e["code"] for e in report.errors] == ["retry_failed"]
    assert [p["status"] for p in env.pending()] == ["confirmed"]
    assert "job_held" in attention_of(env)


def test_a_retry_that_already_landed_is_changed_false_and_is_not_an_error(env: StartEnv) -> None:
    """jobsctl answers a retry of a stale attempt with exit 0 and ``changed: false``."""
    confirmed_launch(env)
    env.fakes.respond("jobsctl", "retry", payload=retried_answer(3, changed=False), first=True)
    report = run_repair(env)
    assert len(retries(env)) == 1
    assert report.retried == [] and report.errors == []
    assert [r["result"] for r in env.audit() if r["action"] == "pending_confirm"] == [
        "attempted",
        "ok",
    ]


def test_a_retry_that_already_landed_clears_job_held_like_a_retry_of_repair(
    env: StartEnv,
) -> None:
    """The job was held at the recorded attempt when it was read, so ``changed: false`` means the
    retry landed between the read and the call: the escalation is over, as after a retry."""
    confirmed_launch(env)
    assert "job_held" in attention_of(env)
    env.fakes.respond("jobsctl", "retry", payload=retried_answer(3, changed=False), first=True)
    run_repair(env)
    assert "job_held" not in attention_of(env)
    assert [p["status"] for p in env.pending()] == ["confirmed"]  # the retry path leaves it too


def test_a_sweep_that_raises_does_not_stop_the_items(
    env: StartEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    arm(env)

    def broken(self: Any) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(repair.Repair, "_sweep", broken)
    report = run_repair(env)
    assert report.restored == [WORK_ID]
    assert [(e["work_id"], e["code"]) for e in report.errors] == [("", "repair_failed")]
    assert "locked" not in json.dumps(report.errors)


def test_a_sweep_of_one_item_that_raises_does_not_stop_the_rest(
    env: StartEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    stale_deferral(env, phase="failed")

    def broken(self: Any, work_id: str, lease: Any) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(repair.Repair, "_forget", broken)
    report = run_repair(env)
    assert [(e["work_id"], e["code"]) for e in report.errors] == [(WORK_ID, "repair_failed")]
    assert "locked" not in json.dumps(report.errors)
    with Leases(env.store).acquire("ticket", WORK_ID, timeout=0):  # the lease was released
        pass


# --- the claim of a held job's item ---------------------------------------------------------------


def claims_made(env: StartEnv) -> list[Any]:
    return env.calls("ticket-queue", "claim")


def test_the_claim_is_renewed_before_a_held_job_is_retried(env: StartEnv) -> None:
    confirmed_launch(env)
    report = run_repair(env)
    (renew,) = claims_made(env)
    assert "--renew" in renew.argv and report.retried == [WORK_ID]
    assert renew.seq < retries(env)[0].seq


def test_a_lost_claim_means_no_retry_and_the_record_stays_confirmed(env: StartEnv) -> None:
    confirmed_launch(env)
    env.fakes.fail_error(
        "ticket-queue",
        20,
        "refused",
        "not held",
        "claim",
        first=True,
        reason="not_held",
        validate=False,
    )
    report = run_repair(env)
    assert retries(env) == [] and report.retried == []
    assert report.claim_lost == [WORK_ID] and report.errors == []
    assert [p["status"] for p in env.pending()] == ["confirmed"]
    assert "job_held" in attention_of(env)
    assert released(env) == []  # the claim is not ours: nothing to release


def test_a_diverged_ticket_cancels_the_held_job_and_rejects_the_record(env: StartEnv) -> None:
    """The ticket was changed by somebody else: the claim is provably not ours (the held job must
    not run against it). Nothing is retried, nothing is released, no claim call is made."""
    confirmed_launch(env)
    with env.store.transaction() as conn:
        attention_store.set_attention(
            conn, WORK_ID, "ticket_diverged", None, actor="auto:t", state_dir=env.state_dir
        )
    report = run_repair(env)
    assert retries(env) == [] and claims_made(env) == []
    assert report.ticket_diverged == [WORK_ID] and report.retried == []
    assert report.canceled == [WORK_ID] and report.errors == []
    assert [c.argv[1] for c in env.calls("jobsctl", "cancel")] == [JOB]
    (record,) = env.pending()
    assert record["status"] == "rejected"
    details = json.loads(record["details"])
    assert details["rejected_by"] == "confirm_recheck" and details["reason"] == "claim_lost"
    assert released(env) == []


@pytest.mark.parametrize("reason", ["claimed", "done", "gone", "skipped", "hidden"])
def test_a_claim_that_is_provably_not_ours_cancels_the_held_job(env: StartEnv, reason: str) -> None:
    confirmed_launch(env)
    env.fakes.fail_error(
        "ticket-queue",
        20,
        "refused",
        "not ours",
        "claim",
        first=True,
        reason=reason,
        validate=False,
    )
    report = run_repair(env)
    assert retries(env) == [] and report.claim_lost == [WORK_ID] and report.canceled == [WORK_ID]
    assert [p["status"] for p in env.pending()] == ["rejected"]
    assert released(env) == []
    assert len(env.calls("ticket-queue", "claim")) == 1  # Repair never takes a new claim


def test_a_failed_cancel_leaves_the_record_confirmed_for_the_next_run(env: StartEnv) -> None:
    confirmed_launch(env)
    env.fakes.fail_error(
        "ticket-queue", 20, "refused", "not ours", "claim", first=True, reason="claimed",
        validate=False,
    )  # fmt: skip
    env.fakes.fail_exit("jobsctl", 12, "cancel", first=True)
    report = run_repair(env)
    assert (
        report.canceled == []
        and [e["code"] for e in report.errors][-1]
        in (
            "lower_failed",
            "job_not_canceled",
        )
        or report.errors
    )
    assert [p["status"] for p in env.pending()] == ["confirmed"]


def test_an_unanswered_claim_renewal_is_reported_and_nothing_is_retried(env: StartEnv) -> None:
    confirmed_launch(env)
    env.fakes.fail_error("ticket-queue", 12, "internal", "x", "claim", first=True, validate=False)
    report = run_repair(env)
    assert retries(env) == [] and report.retried == []
    assert [e["code"] for e in report.errors] == ["claim_unresolved"]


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
