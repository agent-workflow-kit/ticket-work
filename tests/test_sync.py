"""The sync command: lease and rerun, step order, phase scope, the Expiry, Repair, Claims, Agents
and Jobs steps, attention, per-item isolation, idempotence, ``sync KEY`` and ``--dry-run``
(docs/interface.md, Sync order and sync)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from tests.claimfix import entry, listing
from tests.fakes import FakeTools
from tests.helpers import validate_against
from tests.jobfix import (
    AGENT,
    JOB,
    add_job_item,
    agent_result,
    job_object,
    run_entry,
    show_doc,
)
from tests.repairfix import agent_ran, dead_pid, foreground_marker, no_agent
from tests.restorefix import live, revert_plans
from tests.startfix import WORK_ID, StartEnv, make_env
from tests.storefix import add_item
from ticket_work import durations, sync
from ticket_work.cli import main
from ticket_work.leases import Leases


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    made = make_env(monkeypatch, fakes, tmp_path)
    fakes.respond("ticket-queue", "claims", payload=claims_of(made))
    return made


def claims_of(env: StartEnv) -> dict[str, Any]:
    """The claim listing: the claim of ``DEMO-2`` is held and fresh (nothing to renew)."""
    return listing(entry("DEMO-2", holder=env.holder))


def run_sync(
    env: StartEnv, capsys: pytest.CaptureFixture[str], *args: str, actor: str = "auto:cron"
) -> tuple[int, dict[str, Any], str]:
    code = main(env.args("sync", *args, actor=actor))
    captured = capsys.readouterr()
    out = json.loads(captured.out)
    validate_against("cli/sync.json", out)
    return code, out, captured.err


def attention(env: StartEnv, work_id: str = WORK_ID) -> dict[str, Any]:
    row = env.row(work_id)
    assert row is not None
    return {e["reason"]: e["detail"] for e in json.loads(row["attention"])}


def dump(env: StartEnv) -> dict[str, list[dict[str, Any]]]:
    conn = sqlite3.connect(str(env.state_dir / "state.db"))
    conn.row_factory = sqlite3.Row
    try:
        return {
            t: [dict(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1, 2").fetchall()]
            for t in ("work_items", "pending", "events", "outbox", "links")
        }
    finally:
        conn.close()


def write_calls(env: StartEnv) -> list[Any]:
    reads = {"show", "get", "list", "claims", "whoami", "version", "prs", "snapshot"}
    return [c for c in env.fakes.calls() if c.command and c.command[0] not in reads]


# --- lease and rerun -----------------------------------------------------------------------------


def test_a_second_sync_exits_zero_does_nothing_and_asks_for_a_rerun(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    held = Leases(env.store).acquire_sync()
    assert held is not None
    code, out, _ = run_sync(env, capsys)
    assert code == 0 and out["already_running"] is True and out["items"] == []
    assert env.fakes.calls() == []
    assert held.release_sync() is True  # the flag was set for the running sync


def test_a_run_that_finds_the_rerun_flag_runs_its_steps_once_more(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    passes: list[int] = []
    original = sync.Sync._pass  # pyright: ignore[reportPrivateUsage]

    def spy(self: sync.Sync, ps: Any) -> None:
        passes.append(1)
        if len(passes) == 1:  # another sync arrives while this one runs
            assert Leases(env.store).acquire_sync() is None
        original(self, ps)

    monkeypatch.setattr(sync.Sync, "_pass", spy)
    code, out, _ = run_sync(env, capsys)
    assert code == 0 and out["rerun"] is True and len(passes) == 2
    assert env.store.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0


def test_the_sync_lease_is_released_after_a_failed_run(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(self: sync.Sync, ps: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(sync.Sync, "_expiry", boom)
    with pytest.raises(KeyboardInterrupt):
        main(env.args("sync"))
    assert env.store.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0


# --- order and scope -----------------------------------------------------------------------------


def test_the_steps_run_in_the_documented_order(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []
    for name in (
        "_expiry",
        "_repair",
        "_claims",
        "_agents",
        "_jobs",
        "_discovery",
        "_read",
        "_stale",
        "_rules",
        "_cleanup",
        "_attention",
        "_hooks",
    ):
        original = getattr(sync.Sync, name)

        def make(n: str, o: Any) -> Any:
            def wrapped(self: sync.Sync, ps: Any) -> None:
                seen.append(n)
                o(self, ps)

            return wrapped

        monkeypatch.setattr(sync.Sync, name, make(name, original))
    code, _, _ = run_sync(env, capsys)
    assert code == 0
    assert [s.strip("_") for s in seen] == [
        "expiry", "repair", "claims", "agents", "jobs", "discovery", "read",
        "stale", "rules", "cleanup", "attention", "hooks",
    ]  # fmt: skip


def test_agents_and_jobs_skip_finished_items(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    for phase in ("stopped", "failed", "merged"):
        add_item(
            env.store, f"main:{phase.upper()}-1", phase=phase, cleanup_claim="released",
            job=json.dumps({"id": JOB, "status": "failed", "foreground": False}),
        )  # fmt: skip
    env.store.conn.commit()
    code, out, _ = run_sync(env, capsys)
    assert code == 0 and env.fakes.calls("jobsctl") == [] and env.fakes.calls("agent-spawn") == []


# --- Jobs ----------------------------------------------------------------------------------------


def arm_job(env: StartEnv, job_status: str, **job: Any) -> None:
    add_job_item(env, job={"id": JOB, "status": "running", "foreground": False, **job})
    env.store.conn.commit()
    env.fakes.respond("jobsctl", "show", payload=job_object(job_status))


def test_a_failed_job_of_an_agent_that_never_ran_restores_the_start(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    arm_job(env, "failed")
    live(env)
    revert_plans(env)
    no_agent(env)
    code, out, _ = run_sync(env, capsys)
    assert code == 0, out
    row = env.row()
    assert row is not None and row["phase"] == "failed" and row["restore_state"] == "done"
    assert row["cleanup_claim"] == "released"


def test_a_failed_job_of_an_agent_that_ran_sets_job_failed_and_restores_nothing(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    arm_job(env, "failed")
    agent_ran(env)
    env.store.conn.execute(
        "UPDATE work_items SET agent = ?",
        (json.dumps({"id": AGENT, "status": "parked", "needs_attention": None}),),
    )
    env.store.conn.commit()
    code, out, _ = run_sync(env, capsys)
    assert code == 0, out
    assert attention(env)["job_failed"] == {"code": "failed"}
    row = env.row()
    assert row is not None and row["phase"] != "failed" and row["cleanup_claim"] == "held"
    assert [c for c in write_calls(env) if c.tool == "ticketctl"] == []


def test_an_unproven_agent_state_leaves_the_item_and_shows_sync_failed_not_job_failed(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    arm_job(env, "canceled")
    env.fakes.fail_error("agent-spawn", 12, "failed", "boom", "list")
    code, out, err = run_sync(env, capsys)
    assert code == 12 and out["partial"] is True
    assert "job_failed" not in attention(env)
    assert attention(env)["sync_failed"]["code"] in ("adoption_unknown", "agent_unknown")
    assert json.loads(err)["error"]["code"] in ("lower_failed", "partial_results")
    row = env.row()
    assert row is not None and row["phase"] == "starting"


def test_a_pruned_job_counts_as_a_failed_job(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_job_item(env)
    env.store.conn.execute(
        "UPDATE work_items SET agent = ?",
        (json.dumps({"id": AGENT, "status": "parked", "needs_attention": None}),),
    )
    env.store.conn.commit()
    env.fakes.fail_error("jobsctl", 10, "not_found", "no such job", "show")
    agent_ran(env)
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and attention(env)["job_failed"] == {"code": "job_missing"}


def test_a_dead_foreground_run_whose_agent_ran_sets_job_failed(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_job_item(env, job=foreground_marker(dead_pid(), "1"))
    env.store.conn.execute(
        "UPDATE work_items SET agent = ?",
        (json.dumps({"id": AGENT, "status": "parked", "needs_attention": None}),),
    )
    env.store.conn.commit()
    agent_ran(env)
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and attention(env)["job_failed"] == {"code": "foreground_dead"}
    assert env.fakes.calls("jobsctl") == []


def test_a_held_job_with_no_report_sets_job_held_and_clears_when_released(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    arm_job(env, "held")
    env.fakes.respond("agent-spawn", "list", payload={"agents": []})
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and "job_held" in attention(env)
    env.fakes.reset_rules()
    env.fakes.respond("ticket-queue", "claims", payload=claims_of(env))
    env.fakes.respond("agent-spawn", "list", payload={"agents": []})
    env.fakes.respond("jobsctl", "show", payload=job_object("running"))
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and "job_held" not in attention(env)


def test_a_running_job_changes_nothing(env: StartEnv, capsys: pytest.CaptureFixture[str]) -> None:
    arm_job(env, "running")
    env.fakes.respond("agent-spawn", "list", payload={"agents": []})
    run_sync(env, capsys)  # the stored claim settles
    before = dump(env)
    code, out, _ = run_sync(env, capsys)
    assert code == 0 and dump(env) == before and write_calls(env) == []


# --- Agents --------------------------------------------------------------------------------------


def blocked_outcome() -> dict[str, Any]:
    return agent_result("blocked", 13, report_status="blocked")["run"]


def with_agent(env: StartEnv, doc: dict[str, Any], job_status: str = "running") -> None:
    arm_job(env, job_status)
    env.store.conn.execute(
        "UPDATE work_items SET agent = ?",
        (json.dumps({"id": AGENT, "status": "parked", "needs_attention": None}),),
    )
    env.store.conn.commit()
    env.fakes.respond("agent-spawn", "show", payload=doc)


def test_a_live_agent_moves_the_item_to_working_and_refreshes_the_stored_facts(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    doc = show_doc(status="live", attention=None, park_reason=None, csession_id="cs-abcdefgh",
                   runs=[run_entry(None)])  # fmt: skip
    with_agent(env, doc)
    code, _, _ = run_sync(env, capsys)
    row = env.row()
    assert code == 0 and row is not None and row["phase"] == "working"
    assert json.loads(row["agent"]) == {"id": AGENT, "status": "live", "needs_attention": None}


def test_a_blocked_agent_sets_agent_blocked_and_a_live_one_clears_it(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    doc = show_doc(attention="blocked", park_reason="blocked", csession_id="cs-abcdefgh",
                   runs=[run_entry(blocked_outcome())])  # fmt: skip
    doc["agent"]["last_outcome"] = "blocked"
    with_agent(env, doc)
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and attention(env)["agent_blocked"] == {"code": "blocked"}
    env.fakes.reset_rules()
    env.fakes.respond("ticket-queue", "claims", payload=claims_of(env))
    env.fakes.respond("jobsctl", "show", payload=job_object("running"))
    env.fakes.respond(
        "agent-spawn", "show",
        payload=show_doc(status="live", attention=None, park_reason=None,
                         csession_id="cs-abcdefgh", runs=[run_entry(None)]),
    )  # fmt: skip
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and "agent_blocked" not in attention(env)


def test_a_torn_down_agent_of_an_active_item_sets_agent_missing(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    arm_job(env, "running")
    env.store.conn.execute(
        "UPDATE work_items SET agent = ?, phase = 'working'",
        (json.dumps({"id": AGENT, "status": "live", "needs_attention": None}),),
    )
    env.store.conn.commit()
    env.fakes.fail_error(
        "agent-spawn", 10, "not_found", "gone", "show", details={"status": "torn_down"}
    )  # the lower error's own details
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and attention(env)["agent_missing"] == {"code": "torn_down"}


def test_an_item_without_an_agent_adopts_none_and_changes_nothing(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    arm_job(env, "running")
    no_agent(env)
    run_sync(env, capsys)  # the stored claim settles
    before = dump(env)
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and dump(env) == before


def test_a_queued_job_skips_adoption(env: StartEnv, capsys: pytest.CaptureFixture[str]) -> None:
    arm_job(env, "queued", status="queued")
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and env.fakes.calls("agent-spawn") == []


# --- isolation, leases, sync KEY -----------------------------------------------------------------


def test_one_failing_item_does_not_stop_the_others(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    arm_job(env, "running")
    add_item(
        env.store, "main:OTHER-1", phase="starting", agent=None,
        run_started_at="2026-12-07T10:00:00Z",
        job=json.dumps({"id": "jb-bbbbbbbb", "status": "running", "foreground": False}),
    )  # fmt: skip
    env.store.conn.commit()
    env.fakes.respond("agent-spawn", "list", payload={"agents": []})
    env.fakes.fail_error("jobsctl", 12, "version_skew", "boom", "show", argv_has=(JOB,), first=True)
    env.fakes.respond("jobsctl", "show", payload=job_object("running", "jb-bbbbbbbb"),
                      argv_has=("jb-bbbbbbbb",), first=True)  # fmt: skip
    code, out, _ = run_sync(env, capsys)
    assert code == 12 and out["partial"] is True
    by_id = {i["id"]: i for i in out["items"]}
    assert by_id[WORK_ID]["errors"] and by_id["main:OTHER-1"]["errors"] == []
    assert attention(env)["sync_failed"]["step"] == "jobs"
    assert "sync_failed" not in attention(env, "main:OTHER-1")


def test_the_sync_failed_mark_clears_when_the_next_sync_handles_the_item(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    arm_job(env, "running")
    env.fakes.respond("agent-spawn", "list", payload={"agents": []})
    env.fakes.fail_error("jobsctl", 12, "version_skew", "boom", "show", first=True)
    run_sync(env, capsys)
    assert "sync_failed" in attention(env)
    env.fakes.reset_rules()
    env.fakes.respond("ticket-queue", "claims", payload=claims_of(env))
    env.fakes.respond("agent-spawn", "list", payload={"agents": []})
    env.fakes.respond("jobsctl", "show", payload=job_object("running"))
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and "sync_failed" not in attention(env)


def test_an_item_whose_ticket_lease_is_held_is_skipped_without_an_error(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    arm_job(env, "running")
    held = Leases(env.store).acquire("ticket", WORK_ID, timeout=0.0)  # a live process: this one
    try:
        code, out, _ = run_sync(env, capsys)
    finally:
        held.release()
    assert code == 0 and out["errors"] == []
    item = out["items"][0]
    assert item["lease_held"] is True and isinstance(item["lease_age_s"], int)
    assert env.fakes.calls("jobsctl") == []


def test_a_ticket_lease_held_too_long_is_shown_as_sync_failed(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    arm_job(env, "running")
    held = Leases(env.store).acquire("ticket", WORK_ID, timeout=0.0)
    env.store.conn.execute("UPDATE leases SET taken_at = taken_at - 100000 WHERE kind = 'ticket'")
    env.store.conn.commit()
    try:
        code, _, _ = run_sync(env, capsys)
    finally:
        held.release()
    assert code == 0 and attention(env)["sync_failed"] == {"code": "lease_held_long"}


def test_sync_key_restricts_every_step_and_unknown_keys_are_refused(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    arm_job(env, "running")
    add_item(
        env.store, "main:OTHER-1", phase="starting",
        job=json.dumps({"id": "jb-bbbbbbbb", "status": "running", "foreground": False}),
    )  # fmt: skip
    env.store.conn.commit()
    env.fakes.respond("agent-spawn", "list", payload={"agents": []})
    code, out, _ = run_sync(env, capsys, WORK_ID)
    assert code == 0 and [i["id"] for i in out["items"]] == [WORK_ID]
    shown = [c for c in env.fakes.calls("jobsctl") if c.command == ("show",)]
    assert len(shown) == 1 and JOB in shown[0].argv
    code = main(env.args("sync", "main:NOPE-9"))
    assert code == 10
    capsys.readouterr()


def test_dry_run_takes_no_lease_calls_no_tool_and_writes_nothing(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    arm_job(env, "failed")
    before = dump(env)
    code = main(env.args("--dry-run", "sync"))
    out = json.loads(capsys.readouterr().out)
    validate_against("cli/sync.json", out)
    assert code == 0 and out["dry_run"] is True and out["items"][0]["would_events"] == []
    assert env.fakes.calls() == [] and dump(env) == before
    assert env.store.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0


# --- claims and expiry ---------------------------------------------------------------------------


def test_claims_released_counts_the_claims_the_step_released(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from ticket_work import claims

    def fake(*a: Any, **k: Any) -> claims.StepReport:
        return claims.StepReport(released=2, lease_held=["main:X-1"])

    monkeypatch.setattr(claims, "run_step", fake)
    code, out, _ = run_sync(env, capsys)
    assert code == 0 and out["claims_released"] == 2


def test_an_unreadable_claim_listing_is_a_run_failure(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fakes.reset_rules()
    env.fakes.fail_error("ticket-queue", 12, "unavailable", "boom", "claims")
    code, out, err = run_sync(env, capsys)
    assert code == 12 and out["partial"] is True
    assert json.loads(err)["error"]["code"] == "lower_failed"


def test_an_open_pending_start_past_its_expiry_expires_in_sync(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.storefix import add_pending

    add_item(env.store, "main:P-1", phase="pending", cleanup_claim="released")
    add_pending(
        env.store, "main:P-1", "pd-aaaaaaaa", action="start", expires="2026-12-01T00:00:00Z"
    )
    env.store.conn.commit()
    code, out, _ = run_sync(env, capsys)
    assert code == 0
    row = env.store.conn.execute("SELECT status FROM pending").fetchone()
    assert row[0] == "expired"


def test_old_prompt_files_are_swept_and_sync_key_leaves_them(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    import os

    from ticket_work import prompt

    add_job_item(env)
    env.store.conn.commit()
    path = env.state_dir / "prompts"
    path.mkdir(mode=0o700, exist_ok=True)
    name = (
        prompt.write_prompt_file(env.state_dir, "x")
        if hasattr(prompt, "write_prompt_file")
        else None
    )
    assert name is not None
    files = [p for p in path.iterdir()]
    old = durations.now().timestamp() - 3 * 86400
    for f in files:
        os.utime(f, (old, old))
    env.fakes.respond("agent-spawn", "list", payload={"agents": []})
    env.fakes.respond("jobsctl", "show", payload=job_object("running"))
    run_sync(env, capsys, WORK_ID)
    assert list(path.iterdir()) == files
    run_sync(env, capsys)
    assert list(path.iterdir()) == []


# --- idempotence ---------------------------------------------------------------------------------


def test_a_second_sync_over_a_converged_store_changes_nothing(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    doc = show_doc(status="live", attention=None, park_reason=None, csession_id="cs-abcdefgh",
                   runs=[run_entry(None)])  # fmt: skip
    with_agent(env, doc)
    run_sync(env, capsys)
    run_sync(env, capsys)  # the stored claim and phase settle
    settled = dump(env)
    count = len(write_calls(env))
    code, out, _ = run_sync(env, capsys)
    assert code == 0 and dump(env) == settled and len(write_calls(env)) == count
