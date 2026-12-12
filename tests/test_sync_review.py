"""``sync``: the rules of the review round (marks of untouched items, the rerun, the phase scope,
torn-down agents, the guards against hostile sibling output and the exit code classification)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from tests.claimfix import listing
from tests.fakes import FakeTools
from tests.jobfix import (
    AGENT,
    JOB,
    add_job_item,
    agent_object,
    agent_result,
    job_object,
    run_entry,
    show_doc,
    write_artifact,
)
from tests.repairfix import YOUNG, agent_ran, build, dead_pid, foreground_marker, no_agent
from tests.restorefix import live, revert_plans
from tests.startfix import WORK_ID, StartEnv, make_env, sample
from tests.storefix import add_item, add_link, add_pending
from tests.test_sync import arm_job, attention, claims_of, run_sync, with_agent, write_calls
from ticket_work import attention_store, claims, outbox, pending, repair, restore, sync
from ticket_work.leases import Lease, Leases
from ticket_work.startseams import RestoreResult
from ticket_work.statedir import StateError

OTHER = "main:OTHER-1"


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    made = make_env(monkeypatch, fakes, tmp_path)
    fakes.respond("ticket-queue", "claims", payload=claims_of(made))
    return made


def claims_report(*errors: tuple[str, str]) -> claims.StepReport:
    return claims.StepReport(
        errors=[{"work_id": w, "code": c, "message": "boom"} for w, c in errors]
    )


def stored_agent(env: StartEnv, status: str = "parked") -> None:
    env.store.conn.execute(
        "UPDATE work_items SET agent = ?",
        (json.dumps({"id": AGENT, "status": status, "needs_attention": None}),),
    )
    env.store.conn.commit()


def set_mark(env: StartEnv, work_id: str, reason: str, detail: Any) -> None:
    with env.store.transaction() as conn:
        attention_store.set_attention(
            conn, work_id, reason, detail, actor="auto:t", state_dir=env.state_dir
        )


def recorded_hooks(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any]]:
    """Every outbox event enqueued from now on: ``(hook, reason or None)``."""
    seen: list[tuple[str, Any]] = []
    original = outbox.enqueue

    def spy(conn: Any, hook: str, payload: Any, **kw: Any) -> str:
        seen.append((hook, payload.get("reason")))
        return original(conn, hook, payload, **kw)

    monkeypatch.setattr(outbox, "enqueue", spy)
    return seen


# --- marks of items no step covers (1) -----------------------------------------------------------


@pytest.mark.parametrize("phase", ["pending", "merged", "stopped", "failed"])
def test_a_claims_error_marks_an_item_in_any_phase_and_the_next_clean_sync_clears_it(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    add_item(env.store, OTHER, phase=phase, cleanup_claim="released", updated=YOUNG)
    env.store.conn.commit()
    reports = [claims_report((OTHER, "claim_failed")), claims.StepReport()]
    monkeypatch.setattr(claims, "run_step", lambda *a, **k: reports.pop(0))
    code, out, _ = run_sync(env, capsys)
    assert code == 12 and attention(env, OTHER)["sync_failed"] == {
        "step": "claims",
        "code": "claim_failed",
    }
    assert [e["work_id"] for i in out["items"] for e in i["errors"]] == [OTHER]
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and "sync_failed" not in attention(env, OTHER)


def test_an_expiry_error_marks_a_pending_item(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    add_item(env.store, OTHER, phase="pending", cleanup_claim="released")
    add_pending(env.store, OTHER, "pd-aaaaaaaa", action="start", expires="2026-12-14T00:00:00Z")
    env.store.conn.commit()
    monkeypatch.setattr(
        pending, "expire_due", lambda *a, **k: pending.ExpireReport(errors=[("pd-aaaaaaaa", "x")])
    )
    code, _, _ = run_sync(env, capsys)
    assert code == 12 and attention(env, OTHER)["sync_failed"] == {"step": "expiry", "code": "x"}


@pytest.mark.parametrize("phase", ["pending", "stopped", "merged", "failed"])
def test_lease_held_long_clears_when_the_ticket_lease_is_free(
    env: StartEnv, capsys: pytest.CaptureFixture[str], phase: str
) -> None:
    add_item(env.store, OTHER, phase=phase, cleanup_claim="released", updated=YOUNG)
    env.store.conn.commit()
    set_mark(env, OTHER, "sync_failed", {"code": "lease_held_long"})
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and "sync_failed" not in attention(env, OTHER)


def test_an_item_that_is_applying_keeps_the_marks_of_repair(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_item(env.store, OTHER, phase="applying", cleanup_claim="released", updated=YOUNG)
    env.store.conn.commit()
    mark = {"step": "repair", "code": "agent_unknown"}
    set_mark(env, OTHER, "sync_failed", mark)
    run_sync(env, capsys)
    assert attention(env, OTHER)["sync_failed"] == mark


# --- the rerun (2) -------------------------------------------------------------------------------


def spy_passes(monkeypatch: pytest.MonkeyPatch, env: StartEnv, *, every_pass: bool) -> list[int]:
    passes: list[int] = []
    original = sync.Sync._pass  # pyright: ignore[reportPrivateUsage]

    def spy(self: sync.Sync, ps: Any) -> None:
        passes.append(1)
        if every_pass or len(passes) == 1:
            assert Leases(env.store).acquire_sync() is None  # a request arrives mid-run
        original(self, ps)

    monkeypatch.setattr(sync.Sync, "_pass", spy)
    return passes


def test_a_request_arriving_just_before_the_release_is_not_lost(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    passes: list[int] = []
    original_pass = sync.Sync._pass  # pyright: ignore[reportPrivateUsage]
    original = Lease.release_sync
    first: list[int] = []

    def counting(self: sync.Sync, ps: Any) -> None:
        passes.append(1)
        original_pass(self, ps)

    def hooked(self: Lease) -> bool:
        if not first:  # the request comes in after the last pass, before the release
            first.append(1)
            assert Leases(env.store).acquire_sync() is None
        return original(self)

    monkeypatch.setattr(sync.Sync, "_pass", counting)
    monkeypatch.setattr(Lease, "release_sync", hooked)
    code, out, _ = run_sync(env, capsys)
    assert code == 0 and out["rerun"] is True and len(passes) == 2


def test_the_rerun_runs_once_never_in_a_loop(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    passes = spy_passes(monkeypatch, env, every_pass=True)
    code, out, _ = run_sync(env, capsys)
    assert code == 0 and out["rerun"] is True and len(passes) == 2
    assert env.store.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0


def test_the_report_of_a_two_pass_run_keeps_the_errors_of_the_first_pass(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    add_item(env.store, OTHER, phase="merged", cleanup_claim="released", updated=YOUNG)
    env.store.conn.commit()
    reports = [claims_report((OTHER, "claim_failed")), claims.StepReport()]
    monkeypatch.setattr(claims, "run_step", lambda *a, **k: reports.pop(0))
    spy_passes(monkeypatch, env, every_pass=False)
    code, out, err = run_sync(env, capsys)
    assert code == 12 and out["rerun"] is True and out["partial"] is True
    assert [e["code"] for e in out["errors"]] == ["lower_failed"]
    assert json.loads(err)["error"]["code"] == "lower_failed"
    assert [e["step"] for i in out["items"] for e in i["errors"]] == ["claims"]
    assert "sync_failed" not in attention(env, OTHER)  # the clean second pass judged the item


# --- phase scope (4) -----------------------------------------------------------------------------


def test_a_pending_item_with_a_stored_agent_is_read_only(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_item(env.store, OTHER, phase="pending", cleanup_claim="released")
    env.store.conn.execute(
        "UPDATE work_items SET agent = ? WHERE id = ?",
        (json.dumps({"id": AGENT, "status": "parked", "needs_attention": None}), OTHER),
    )
    env.store.conn.commit()
    doc = show_doc(status="live", attention=None, park_reason=None, csession_id="cs-abcdefgh",
                   runs=[run_entry(None)])  # fmt: skip
    env.fakes.respond("agent-spawn", "show", payload=doc)
    code, _, _ = run_sync(env, capsys)
    assert code == 0
    row = env.row(OTHER)
    assert row is not None and row["phase"] == "pending"
    assert json.loads(row["agent"])["status"] == "live"
    assert {c.command[0] for c in env.fakes.calls("agent-spawn")} == {"show"}
    assert env.fakes.calls("jobsctl") == [] and write_calls(env) == []


def test_a_pending_item_without_an_agent_is_not_adopted(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_item(env.store, OTHER, phase="pending", cleanup_claim="released")
    env.store.conn.commit()
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and env.fakes.calls("agent-spawn") == []


def test_an_applying_item_is_left_to_repair_by_agents_jobs_and_claims(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_job_item(env, phase="applying", updated=YOUNG)
    stored_agent(env)
    env.fakes.respond("ticket-queue", "claims", payload=listing(), first=True)  # no claim listed
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and env.fakes.calls("agent-spawn") == [] and env.fakes.calls("jobsctl") == []
    assert write_calls(env) == []  # no re-take, no release, no restore
    row = env.row()
    assert row is not None and row["phase"] == "applying" and row["cleanup_claim"] == "held"


def test_repair_leaves_an_old_item_of_an_other_phase_alone(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_job_item(env, phase="working", job={"id": None, "status": "running", "foreground": False})
    env.store.conn.execute("UPDATE work_items SET updated = '2026-12-01T00:00:00Z'")
    env.store.conn.commit()
    no_agent(env)
    live(env)
    revert_plans(env)
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and write_calls(env) == []
    row = env.row()
    assert row is not None and row["phase"] == "working"


def test_a_young_stopped_item_keeps_its_claim_and_a_closed_record_is_not_expired(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_item(env.store, OTHER, phase="stopped", cleanup_claim="held", updated=YOUNG)
    add_item(env.store, "main:OTHER-2", phase="working", cleanup_claim="released",
             run_started_at="2026-12-07T10:00:00Z")  # fmt: skip
    no_agent(env)
    add_pending(env.store, "main:OTHER-2", "pd-bbbbbbbb", status="rejected",
                expires="2026-12-01T00:00:00Z")  # fmt: skip
    env.store.conn.commit()
    code, out, _ = run_sync(env, capsys)
    assert code == 0 and write_calls(env) == [], out["errors"]
    row = env.row(OTHER)
    assert row is not None and row["cleanup_claim"] == "held"
    status = env.store.conn.execute("SELECT status FROM pending").fetchone()[0]
    assert status == "rejected"


# --- torn-down agents (5) ------------------------------------------------------------------------


def test_a_tearing_down_agent_sets_job_failed_not_agent_missing(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    arm_job(env, "running")
    stored_agent(env, "live")
    env.fakes.fail_error(
        "agent-spawn", 10, "not_found", "gone", "show", details={"status": "tearing_down"}
    )
    code, _, _ = run_sync(env, capsys)
    assert code == 0
    assert attention(env)["job_failed"] == {"code": "tearing_down"}
    assert "agent_missing" not in attention(env)


def test_the_tombstone_of_a_torn_down_agent_sets_agent_missing_like_exit_10(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    doc = show_doc(status="torn_down", attention=None, park_reason=None, runs=[])
    doc["agent"]["torn_down_at"] = "2026-12-07T11:00:00Z"
    with_agent(env, doc)
    # the pinned tombstone shape differs from a live agent in many nulls: not validated here
    env.fakes.respond("agent-spawn", "show", payload=doc, validate=False, first=True)
    code, out, _ = run_sync(env, capsys)
    assert code == 0 and attention(env)["agent_missing"] == {"code": "torn_down"}, out["errors"]
    row = env.row()
    assert row is not None and json.loads(row["agent"])["status"] == "parked"  # not refreshed


def test_agent_missing_survives_while_the_agent_stays_gone_and_clears_when_it_is_found(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    arm_job(env, "running")
    stored_agent(env)
    set_mark(env, WORK_ID, "agent_missing", "unknown_agent")
    env.fakes.fail_error("agent-spawn", 10, "not_found", "gone", "show", first=True)
    run_sync(env, capsys)
    assert attention(env)["agent_missing"] == {"code": "unknown_agent"}
    env.fakes.respond("agent-spawn", "show", payload=show_doc(), first=True)
    run_sync(env, capsys)
    assert "agent_missing" not in attention(env)


# --- session_missing (8) -------------------------------------------------------------------------


def test_a_session_missing_agent_adds_agent_missing_once_over_three_syncs(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    doc = show_doc(attention="session_missing", park_reason="session_missing")
    with_agent(env, doc)
    results: list[str] = []
    original = attention_store.set_attention

    def spy(*a: Any, **k: Any) -> str:
        found = original(*a, **k)
        if a[2] == "agent_missing":
            results.append(found)
        return found

    monkeypatch.setattr(attention_store, "set_attention", spy)
    hooks = recorded_hooks(monkeypatch)
    sinces: list[str] = []
    for _ in range(3):
        code, _, _ = run_sync(env, capsys)
        assert code == 0
        row = env.row()
        assert row is not None
        sinces.append(
            next(e["since"] for e in json.loads(row["attention"]) if e["reason"] == "agent_missing")
        )
    assert attention(env)["agent_missing"] == {"code": "session_missing"}
    assert results.count(attention_store.ADDED) == 1 and len(set(sinces)) == 1
    assert hooks.count(("post-attention", "agent_missing")) == 1


# --- sync KEY (9, 11 j) --------------------------------------------------------------------------


def test_sync_key_passes_only_to_expiry_repair_and_claims(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    add_item(env.store, OTHER, phase="working", cleanup_claim="released")
    env.store.conn.commit()
    seen: dict[str, list[Any]] = {"expiry": [], "repair": [], "claims": []}
    real_expire, real_repair, real_claims = pending.expire_due, repair.Repair.run, claims.run_step

    def expire(*a: Any, **k: Any) -> Any:
        seen["expiry"].append(k.get("only"))
        return real_expire(*a, **k)

    def run(self: repair.Repair, work_id: str | None = None) -> Any:
        seen["repair"].append(work_id)
        return real_repair(self, work_id)

    def step(*a: Any, **k: Any) -> Any:
        seen["claims"].append(k.get("only"))
        return real_claims(*a, **k)

    monkeypatch.setattr(pending, "expire_due", expire)
    monkeypatch.setattr(repair.Repair, "run", run)
    monkeypatch.setattr(claims, "run_step", step)
    run_sync(env, capsys, OTHER)
    assert seen == {"expiry": [OTHER], "repair": [OTHER], "claims": [OTHER]}
    run_sync(env, capsys)
    assert seen == {"expiry": [OTHER, None], "repair": [OTHER, None], "claims": [OTHER, None]}


@pytest.mark.parametrize(
    "hostile",
    ["--json", "-x", "\x00", "\x1b[31mPROJ-1", "PROJ-1\n", "A" * 100_000, "$(true)", "é☃", ""],
)
def test_sync_with_a_hostile_key_is_a_usage_error_not_a_crash(
    env: StartEnv, hostile: str, capsys: pytest.CaptureFixture[str]
) -> None:
    from ticket_work.cli import main

    add_item(env.store, OTHER, phase="working", cleanup_claim="released")
    env.store.conn.commit()
    code = main(env.args("sync", "--", hostile))
    out = json.loads(capsys.readouterr().out)
    assert code == 2 and out["error"]["code"] == "invalid_argument"
    assert env.fakes.calls() == []


# --- the restore of the Jobs step (10, 11 a d) ---------------------------------------------------


def prime_restore(env: StartEnv) -> None:
    live(env)
    revert_plans(env)
    no_agent(env)


def test_a_deferred_restore_is_shown_and_the_next_sync_retries_it(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    arm_job(env, "failed")
    prime_restore(env)
    with monkeypatch.context() as patch:
        patch.setattr(restore.StoreRestorer, "restore", lambda self, r: RestoreResult("deferred"))
        code, out, _ = run_sync(env, capsys)
    assert code == 12 and out["partial"] is True
    assert attention(env)["sync_failed"] == {"step": "jobs", "code": "restore_deferred"}
    row = env.row()
    assert row is not None and row["phase"] == "starting"
    code, _, _ = run_sync(env, capsys)
    row = env.row()
    assert code == 0 and row is not None and row["phase"] == "failed"
    assert "sync_failed" not in attention(env)


def test_the_restore_of_a_dead_job_releases_plainly_and_fires_post_start_failed(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    arm_job(env, "canceled")
    prime_restore(env)
    hooks = recorded_hooks(monkeypatch)
    code, _, _ = run_sync(env, capsys)
    assert code == 0
    released = env.fakes.calls("ticket-queue")
    released = [c for c in released if c.command == ("release",)]
    assert len(released) == 1 and "--failed" not in released[0].argv
    assert ("post-start-failed", None) in [(h, None) for h, _ in hooks]
    assert env.store.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0


def test_a_dead_job_of_a_working_item_whose_agent_never_ran_sets_job_failed_only(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_job_item(env, phase="working", job={"id": JOB, "status": "running", "foreground": False})
    env.store.conn.commit()
    prime_restore(env)
    env.fakes.respond("jobsctl", "show", payload=job_object("failed"), first=True)
    code, out, _ = run_sync(env, capsys)
    assert code == 0 and attention(env)["job_failed"] == {"code": "failed"}, out["errors"]
    row = env.row()
    assert row is not None and row["phase"] == "working" and row["cleanup_claim"] == "held"
    assert write_calls(env) == []


@pytest.mark.parametrize("how", ["launching", "unreadable"])
def test_an_unproven_agent_state_changes_nothing_at_all(
    env: StartEnv, capsys: pytest.CaptureFixture[str], how: str
) -> None:
    arm_job(env, "failed")
    prime_restore(env)
    stored_agent(env)
    if how == "launching":
        env.fakes.respond(
            "agent-spawn", "show", first=True,
            payload=show_doc(status="launching", attention=None, park_reason=None),
        )  # fmt: skip
    else:
        env.fakes.fail_error("agent-spawn", 12, "failed", "boom", "show", first=True)
    code, _, _ = run_sync(env, capsys)
    assert code == 12 and "job_failed" not in attention(env)
    assert write_calls(env) == []
    row = env.row()
    assert row is not None and row["phase"] == "starting" and row["cleanup_claim"] == "held"


# --- isolation of errors (11 b c) ----------------------------------------------------------------


def test_a_lease_error_that_is_not_busy_is_the_failure_of_the_item_not_a_held_lease(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    arm_job(env, "running")
    original = Leases.acquire

    def acquire(self: Leases, kind: str, key: str, *a: Any, **k: Any) -> Lease:
        if kind == "ticket" and key == WORK_ID:
            raise StateError("state_corrupt", "the lease row is unreadable")
        return original(self, kind, key, *a, **k)

    monkeypatch.setattr(Leases, "acquire", acquire)
    code, out, _ = run_sync(env, capsys)
    assert code == 1
    item = next(i for i in out["items"] if i["id"] == WORK_ID)
    assert item["lease_held"] is False and item["errors"]
    assert "lease_age_s" not in item


@pytest.mark.parametrize(
    "reason",
    ["lease_lost", "state_io", "schema_newer", "unsafe_state_dir", "migration_invalid",
     "instance_mismatch", "no_transaction"],
)  # fmt: skip
def test_a_fatal_state_error_ends_the_run_and_any_other_stays_with_its_item(
    env: StartEnv, reason: str
) -> None:
    services, store = build(env)
    try:
        runner = sync.Sync(services, sync.SyncRequest())
        ps = sync._Pass(None)  # pyright: ignore[reportPrivateUsage]
        with pytest.raises(StateError) as caught:
            with runner._isolated(ps, "agents", WORK_ID):  # pyright: ignore[reportPrivateUsage]
                raise StateError(reason, "x")
        assert caught.value.reason == reason and ps.errors == []
        with runner._isolated(ps, "agents", WORK_ID):  # pyright: ignore[reportPrivateUsage]
            raise StateError("state_corrupt", "x")
        assert [e["step"] for e in ps.errors] == ["agents"]
    finally:
        store.close()


def test_a_lost_sync_lease_aborts_the_run_and_frees_the_lease(
    env: StartEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_job_item(env)
    env.store.conn.commit()

    def lost(self: sync.Sync, ps: Any) -> None:
        raise StateError("lease_lost", "taken over")

    monkeypatch.setattr(sync.Sync, "_agents", lost)
    services, store = build(env)
    try:
        with pytest.raises(StateError):
            sync.Sync(services, sync.SyncRequest()).run()
    finally:
        store.close()
    assert env.fakes.calls("jobsctl") == []  # no later step ran


# --- hostile sibling output (11 f g) -------------------------------------------------------------


def test_a_show_for_another_agent_is_rejected(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    doc = show_doc(status="live", attention=None, park_reason=None, csession_id="cs-abcdefgh",
                   runs=[run_entry(None)])  # fmt: skip
    doc["agent"]["agent_id"] = "ag-zzzzzzzz"
    with_agent(env, doc)
    code, _, _ = run_sync(env, capsys)
    assert code == 12 and attention(env)["sync_failed"] == {"step": "agents", "code": "bad_output"}
    row = env.row()
    assert row is not None and row["phase"] == "starting"
    assert json.loads(row["agent"])["status"] == "parked"


@pytest.mark.parametrize("how", ["other_id", "not_ours"])
def test_a_job_answer_that_is_not_this_items_is_rejected(
    env: StartEnv, capsys: pytest.CaptureFixture[str], how: str
) -> None:
    arm_job(env, "running")
    prime_restore(env)
    wrong = (
        job_object("failed", "jb-bbbbbbbb")
        if how == "other_id"
        else job_object("failed", labels=["ticket=DEMO-2"])
    )
    env.fakes.respond("jobsctl", "show", payload=wrong, first=True)
    code, _, _ = run_sync(env, capsys)
    assert code == 12 and attention(env)["sync_failed"] == {"step": "jobs", "code": "bad_output"}
    assert write_calls(env) == []
    row = env.row()
    assert row is not None and row["phase"] == "starting"
    assert json.loads(row["job"])["status"] == "running"


def test_a_malformed_stored_job_id_is_never_sent_to_jobsctl(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_job_item(env, job={"id": "--evil", "status": "running", "foreground": False})
    env.store.conn.commit()
    code, _, _ = run_sync(env, capsys)
    assert code == 1 and attention(env)["sync_failed"] == {"step": "jobs", "code": "state_corrupt"}
    assert env.fakes.calls("jobsctl") == []


def foreground_item(env: StartEnv, pid: int, start: str | None) -> None:
    add_job_item(env, job=foreground_marker(pid, start))
    stored_agent(env)
    agent_ran(env)


def test_a_foreground_run_with_another_start_time_is_not_an_active_run(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    foreground_item(env, os.getpid(), "not-the-start-time")  # a reused PID
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and attention(env)["job_failed"] == {"code": "foreground_dead"}


def test_a_foreground_run_of_a_live_process_is_active(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.repairfix import own_pid_and_start

    pid, start = own_pid_and_start(env)
    foreground_item(env, pid, start)
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and "job_failed" not in attention(env)
    row = env.row()
    assert row is not None and json.loads(row["job"])["status"] == "running"


@pytest.mark.parametrize("pid", [0, -5, True, "7"])
def test_a_foreground_marker_without_a_usable_pid_is_never_judged(
    env: StartEnv, capsys: pytest.CaptureFixture[str], pid: Any
) -> None:
    foreground_item(env, pid, None)
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and "job_failed" not in attention(env)
    assert dead_pid() > 0  # the helper itself still works


# --- the attention table (11 h) ------------------------------------------------------------------


def blocked_doc(*, last_outcome: str | None, attention_value: str | None = None) -> dict[str, Any]:
    doc = show_doc(attention=attention_value, park_reason="blocked", csession_id="cs-abcdefgh",
                   runs=[run_entry(None)])  # fmt: skip
    doc["agent"]["last_outcome"] = last_outcome
    return doc


def test_agent_blocked_stays_until_the_agent_is_live_or_done(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    with_agent(env, blocked_doc(last_outcome="blocked"))
    set_mark(env, WORK_ID, "agent_blocked", "blocked")
    run_sync(env, capsys)
    assert attention(env)["agent_blocked"] == {"code": "blocked"}  # parked, not done: it stays
    env.fakes.respond("agent-spawn", "show", payload=blocked_doc(last_outcome="done"), first=True)
    run_sync(env, capsys)
    assert "agent_blocked" not in attention(env)


def test_agent_failed_stays_until_a_valid_artifact_and_the_artifact_is_stored_once(
    env: StartEnv, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    failed = show_doc(attention="timeout", park_reason="timeout", csession_id="cs-abcdefgh",
                      runs=[run_entry(None)])  # fmt: skip
    failed["agent"]["last_outcome"] = "timeout"
    with_agent(env, failed)
    set_mark(env, WORK_ID, "agent_failed", "timeout")
    run_sync(env, capsys)
    assert attention(env)["agent_failed"] == {"code": "timeout"}
    outcome = agent_result("done", 0, artifact=write_artifact(tmp_path))["run"]
    done = show_doc(attention=None, park_reason="done", csession_id="cs-abcdefgh",
                    runs=[run_entry(outcome)])  # fmt: skip
    done["agent"]["last_outcome"] = "done"
    env.fakes.respond("agent-spawn", "show", payload=done, first=True)
    # a pull request exists (no_pr otherwise); merged facts, so that Read has nothing to ask
    merged = {"state": "merged", "draft": False, "head_sha": None, "head_ref": None}
    merged.update(base_ref="main", is_fork=False, merged_head_sha=None, updated_at=YOUNG)
    merged.update(activity_at=YOUNG)
    add_link(env.store, WORK_ID, "p1", state="linked", facts=json.dumps(merged))
    env.store.conn.commit()
    code, _, _ = run_sync(env, capsys)
    row = env.row()
    assert code == 0 and "agent_failed" not in attention(env)
    assert row is not None and row["last_artifact"] is not None
    first = row["last_artifact"]
    run_sync(env, capsys)
    row = env.row()
    assert row is not None and row["last_artifact"] == first


def test_a_done_agent_without_a_valid_artifact_sets_agent_failed(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    outcome = agent_result("done", 0, report_status="done")["run"]
    done = show_doc(attention=None, park_reason="done", csession_id="cs-abcdefgh",
                    runs=[run_entry(outcome)])  # fmt: skip
    done["agent"]["last_outcome"] = "done"
    with_agent(env, done)
    run_sync(env, capsys)
    assert attention(env)["agent_failed"]["code"].startswith("artifact_")
    row = env.row()
    assert row is not None and row["last_artifact"] is None


def test_ambiguous_adoption_sets_agent_missing_and_one_candidate_is_stored(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    arm_job(env, "running")
    second = agent_object(agent_id="ag-zzzzzzzz")
    env.fakes.respond(
        "agent-spawn", "list", payload={"agents": [agent_object(), second]}, validate=False
    )
    env.fakes.respond("wtctl", "show", payload={**sample("wtctl/show/default"), "branch": branch()})
    run_sync(env, capsys)
    assert attention(env)["agent_missing"] == {"code": "ambiguous"}
    row = env.row()
    assert row is not None and row["agent"] is None
    env.fakes.respond("agent-spawn", "list", payload={"agents": [agent_object()]},
                      validate=False, first=True)  # fmt: skip
    env.fakes.respond("agent-spawn", "show", payload=show_doc())
    run_sync(env, capsys)
    row = env.row()
    assert row is not None and json.loads(row["agent"])["id"] == AGENT
    assert "agent_missing" not in attention(env)


def branch() -> str:
    from tests.jobfix import BRANCH

    return BRANCH


def test_an_in_review_item_stays_in_review_and_a_parked_starting_item_stays_starting(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    live_doc = show_doc(status="live", attention=None, park_reason=None, csession_id="cs-abcdefgh",
                        runs=[run_entry(None)])  # fmt: skip
    with_agent(env, live_doc)
    env.store.conn.execute("UPDATE work_items SET phase = 'in_review'")
    env.store.conn.commit()
    run_sync(env, capsys)
    row = env.row()
    assert row is not None and row["phase"] == "in_review"
    env.store.conn.execute("UPDATE work_items SET phase = 'starting'")
    env.store.conn.commit()
    env.fakes.respond("agent-spawn", "show", payload=show_doc(), first=True)  # parked, no run
    run_sync(env, capsys)
    row = env.row()
    assert row is not None and row["phase"] == "starting"


# --- job facts and the config (11 i) -------------------------------------------------------------


def test_the_job_status_is_stored_when_it_changes(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    arm_job(env, "running", status="queued")
    no_agent(env)
    run_sync(env, capsys)
    row = env.row()
    assert row is not None and json.loads(row["job"])["status"] == "running"


def test_no_job_is_read_when_jobs_are_disabled_but_a_foreground_run_still_is(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    env = make_env(monkeypatch, fakes, tmp_path, extra="jobs:\n  enabled: false\n")
    fakes.respond("ticket-queue", "claims", payload=claims_of(env))
    arm_job(env, "failed")
    no_agent(env)
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and fakes.calls("jobsctl") == []
    assert "job_failed" not in attention(env)
    env.store.conn.execute(
        "UPDATE work_items SET job = ?", (json.dumps(foreground_marker(dead_pid(), "1")),)
    )
    env.store.conn.commit()
    stored_agent(env)
    agent_ran(env)
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and attention(env)["job_failed"] == {"code": "foreground_dead"}


def test_job_held_follows_a_held_job_without_a_report_and_keeps_its_detail(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    arm_job(env, "held")
    no_agent(env)
    set_mark(env, WORK_ID, "job_held", "launch_escalated")
    run_sync(env, capsys)
    assert attention(env)["job_held"] == {"code": "launch_escalated"}  # the stored detail stays
    env.store.conn.execute("UPDATE work_items SET last_report = ?", (json.dumps({"status": "x"}),))
    env.store.conn.commit()
    run_sync(env, capsys)
    assert "job_held" not in attention(env)  # an agent report ends it


def test_a_held_job_with_a_report_sets_no_job_held(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    arm_job(env, "held")
    no_agent(env)
    env.store.conn.execute("UPDATE work_items SET last_report = ?", (json.dumps({"status": "x"}),))
    env.store.conn.commit()
    run_sync(env, capsys)
    assert "job_held" not in attention(env)


# --- the exit code (11 k) ------------------------------------------------------------------------


def second_job_item(env: StartEnv) -> None:
    add_item(
        env.store, OTHER, phase="starting", agent=None, run_started_at="2026-12-07T10:00:00Z",
        job=json.dumps({"id": "jb-bbbbbbbb", "status": "running", "foreground": False}),
    )  # fmt: skip
    env.store.conn.commit()
    env.fakes.respond("jobsctl", "show", payload=job_object("running", "jb-bbbbbbbb"),
                      argv_has=("jb-bbbbbbbb",), first=True)  # fmt: skip
    no_agent(env)


def test_only_internal_failures_exit_1_with_the_internal_code(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_job_item(env, job={"id": "--evil", "status": "running", "foreground": False})
    env.store.conn.commit()
    code, out, err = run_sync(env, capsys)
    assert code == 1 and out["partial"] is True
    assert json.loads(err)["error"]["code"] == "internal"


def test_a_handled_item_beside_a_failed_one_exits_partial_results(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    arm_job(env, "running")
    second_job_item(env)
    env.fakes.fail_error("jobsctl", 12, "version_skew", "boom", "show", argv_has=(JOB,), first=True)
    code, out, err = run_sync(env, capsys)
    assert code == 12 and json.loads(err)["error"]["code"] == "partial_results", out["errors"]


def test_no_handled_item_exits_lower_failed(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    arm_job(env, "running")
    env.fakes.fail_error("jobsctl", 12, "version_skew", "boom", "show", first=True)
    no_agent(env)
    code, _, err = run_sync(env, capsys)
    assert code == 12 and json.loads(err)["error"]["code"] == "lower_failed"
