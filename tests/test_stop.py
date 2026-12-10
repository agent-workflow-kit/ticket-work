"""``stop`` by phase: refusals, the five steps, dismissals, the human exit of an ``applying`` item,
and the records of the item (docs/interface.md, stop; Pending confirmations)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.fakes import FakeTools
from tests.startfix import WORK_ID, StartEnv
from tests.stopfix import (
    STOPPED_AUTO,
    agent_status,
    attention,
    cancels,
    events,
    job_status,
    open_record,
    outbox_hooks,
    phase,
    prime_rule,
    releases,
    stop,
    stop_env,
    writes,
)
from ticket_work import attention_store, workstore

DETAILS: dict[str, dict[str, str]] = {
    "rule_failed": {"event": "pr_merged", "reason": "from_mismatch"},
    "restore_failed": {"code": "status_moved"},
}


def seed_attention(env: StartEnv, *reasons: str) -> None:
    with env.store.transaction() as conn:
        for reason in reasons:
            attention_store.set_attention(
                conn, WORK_ID, reason, DETAILS.get(reason), actor="auto:t", state_dir=env.state_dir
            )


def status_of(env: StartEnv, pid: str) -> str:
    return next(p["status"] for p in env.pending() if p["id"] == pid)


@pytest.mark.parametrize("phase_name", ["starting", "working", "in_review"])
def test_stop_runs_the_steps_in_order_and_keeps_the_agent(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    phase_name: str,
) -> None:
    env = stop_env(monkeypatch, fakes, tmp_path, phase=phase_name)
    seed_attention(env, "job_failed", "pr_idle", "teardown_refused")
    with env.store.transaction() as conn:
        workstore.update_item(conn, WORK_ID, pending_answer="the answer")
    code, out = stop(env, capsys)
    assert code == 0, out
    assert out["stopped"] is True and out["claim_released"] is True and out["pending"] is None
    assert out["work"]["phase"] == "stopped" and out["dry_run"] is False
    assert [c.argv[1] for c in cancels(env)] == ["jb-aaaaaaaa"]
    assert "--force" not in cancels(env)[0].argv  # a plain cancel, never forced
    assert len(releases(env)) == 1 and "--failed" not in releases(env)[0].argv
    row = env.row()
    assert row is not None
    assert row["cleanup_claim"] == "released" and row["claim"] is None
    assert row["pending_answer"] is None
    assert row["agent"] is not None and json.loads(row["agent"])["id"] == "ag-abcdefgh"
    assert attention(env) == ["teardown_refused"]  # the one reason that stays
    assert env.fakes.calls(
        "agent-spawn",
    ) and not env.calls("agent-spawn", "stop")
    order = [r["action"] for r in env.audit() if r["result"] != "attempted"]
    assert order.index("restore") < order.index("claim_release")  # the cancel, then the release


def test_stop_makes_no_pending_record_of_its_own(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = stop_env(monkeypatch, fakes, tmp_path)
    code, _ = stop(env, capsys)
    assert code == 0
    assert env.pending() == []
    # no rule for the event: its hook fires and nothing else
    assert [(e["event"], e["outcome"], e["reason"]) for e in events(env)] == [
        ("stopped", "skipped", "no_rule")
    ]
    hooks = [h for h, _ in outbox_hooks(env)]
    assert hooks == ["post-status"] or hooks == []  # delivered rows are deleted
    assert writes(env) == []


def test_a_stopped_item_stops_again_with_no_call(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = stop_env(monkeypatch, fakes, tmp_path)
    assert stop(env, capsys)[0] == 0
    before = len(env.fakes.calls())
    code, out = stop(env, capsys)
    assert code == 0 and out["stopped"] is True and out["claim_released"] is False
    assert len(env.fakes.calls()) == before


def test_a_running_job_refuses_with_live_and_cancels_nothing(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = stop_env(monkeypatch, fakes, tmp_path, job_status="running")
    code, out = stop(env, capsys)
    assert code == 20 and out["error"]["reason"] == "live"
    assert cancels(env) == [] and releases(env) == []
    assert phase(env) == "starting"
    assert env.pending() == []


@pytest.mark.parametrize("status", ["live", "launching"])
def test_a_live_agent_refuses_with_live_and_changes_nothing(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    status: str,
) -> None:
    env = stop_env(monkeypatch, fakes, tmp_path)
    open_record(env, "launch", job_id="jb-aaaaaaaa")
    agent_status(env, status)
    code, out = stop(env, capsys)
    assert code == 20 and out["error"]["reason"] == "live"
    assert cancels(env) == [] and releases(env) == []
    assert phase(env) == "starting"
    assert [p["status"] for p in env.pending()] == ["open"]  # nothing is closed by a refusal


def test_a_dry_run_changes_nothing(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = stop_env(monkeypatch, fakes, tmp_path)
    code, out = stop(env, capsys, "--dry-run")
    assert code == 0 and out["dry_run"] is True and out["stopped"] is False
    assert cancels(env) == [] and releases(env) == []
    assert phase(env) == "starting" and events(env) == []


def test_a_job_that_is_not_ours_is_never_canceled(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = stop_env(monkeypatch, fakes, tmp_path)
    job_status(env, "queued", labels=["ticket=DEMO-2", "owner=somebody-else"])
    code, _ = stop(env, capsys)
    assert code == 0 and cancels(env) == []  # the stored id names a job that is not ticket-work's
    assert phase(env) == "stopped"


def test_a_job_that_a_runner_took_in_between_refuses_with_live(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = stop_env(monkeypatch, fakes, tmp_path)
    # the pinned jobsctl: cancel of a running job by id is exit 20 ``refused`` / ``live`` (an
    # error envelope, validated by the fake); the records closed by step 1 stay closed
    env.fakes.fail_error(
        "jobsctl", 20, "refused", command="cancel", reason="live", details={"job_id": "jb-aaaaaaaa"}
    )
    open_record(env, "launch", job_id="jb-aaaaaaaa")
    code, out = stop(env, capsys)
    assert code == 20 and out["error"]["reason"] == "live"
    assert phase(env) == "starting" and releases(env) == []
    assert [p["status"] for p in env.pending()] == ["rejected"]
    # a repeated stop completes it once the job can be canceled
    env.fakes.reset_rules()
    from tests.jobfix import prime_job
    from tests.stopfix import show_agent_parked

    prime_job(env)
    job_status(env, "queued")
    show_agent_parked(env)
    code, _ = stop(env, capsys)
    assert code == 0 and phase(env) == "stopped"


def test_an_unverifiable_agent_search_is_a_lower_failure_not_a_stop(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = stop_env(monkeypatch, fakes, tmp_path, agent=False)
    env.fakes.fail_exit("agent-spawn", 12, "list", first=True)
    code, out = stop(env, capsys)
    assert code == 12 and out["error"]["reason"] == "adoption_unknown"
    assert phase(env) == "starting" and cancels(env) == []


def adoptable(env: StartEnv, *, status: str) -> None:
    from tests.jobfix import BRANCH, agent_object
    from tests.startfix import sample

    env.fakes.respond(
        "agent-spawn",
        "list",
        payload={"agents": [agent_object(status=status)]},
        validate=False,
        first=True,
    )
    env.fakes.respond(
        "wtctl", "show", payload={**sample("wtctl/show/default"), "branch": BRANCH}, first=True
    )


def test_a_live_adopted_agent_refuses_and_is_not_stored(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = stop_env(monkeypatch, fakes, tmp_path, agent=False)
    adoptable(env, status="live")
    agent_status(env, "live")
    code, out = stop(env, capsys)
    assert code == 20 and out["error"]["reason"] == "live"
    row = env.row()
    assert row is not None and row["agent"] is None  # a refused stop writes nothing: not adopted
    assert cancels(env) == [] and phase(env) == "starting"


def test_an_adopted_parked_agent_lets_the_stop_through(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = stop_env(monkeypatch, fakes, tmp_path, agent=False)
    adoptable(env, status="parked")
    code, _ = stop(env, capsys)
    assert code == 0 and phase(env) == "stopped"
    row = env.row()
    assert (
        row is not None and json.loads(row["agent"])["id"] == "ag-abcdefgh"
    )  # kept, never torn down


def test_a_lookalike_agent_of_another_store_is_not_adopted(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from tests.jobfix import agent_object

    env = stop_env(monkeypatch, fakes, tmp_path, agent=False)
    fake = agent_object(status="live", labels=["ticket=DEMO-22", "owner=ticket-work-x"])
    env.fakes.respond("agent-spawn", "list", payload={"agents": [fake]}, validate=False, first=True)
    code, _ = stop(env, capsys)
    assert code == 0 and phase(env) == "stopped"  # the label check rejected it: nothing is live
    assert not env.calls("agent-spawn", "show")  # and nothing was asked about it


# --- the records of the item ---------------------------------------------------------------------


def test_every_open_record_is_closed_but_the_stopped_transition(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = stop_env(monkeypatch, fakes, tmp_path)
    launch = open_record(env, "launch", job_id="jb-aaaaaaaa")
    move = open_record(env, "transition", event="pr_opened", event_key="once")
    note = open_record(env, "comment", event="pr_merged", event_key="k")
    keep = open_record(env, "transition", event="stopped", event_key="once")
    code, _ = stop(env, capsys)
    assert code == 0
    assert [status_of(env, p) for p in (launch, move, note)] == ["rejected"] * 3
    assert status_of(env, keep) == "open"
    reasons = {p["id"]: json.loads(p["details"]).get("reason") for p in env.pending()}
    assert reasons[launch] == reasons[move] == reasons[note] == "stopped"


def test_a_confirmed_launch_record_is_consumed_so_it_approves_no_later_run(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = stop_env(monkeypatch, fakes, tmp_path)
    pid = open_record(env, "launch", job_id="jb-aaaaaaaa", attempt=2)
    with env.store.transaction() as conn:
        workstore.update_pending(conn, pid, status="confirmed", resolved="2026-12-07T12:00:00Z")
        conn.execute("UPDATE pending SET escalated_by = 'pre-launch' WHERE id = ?", (pid,))
    code, _ = stop(env, capsys)
    assert code == 0
    row = next(p for p in env.pending() if p["id"] == pid)
    details = json.loads(row["details"])
    assert row["status"] == "confirmed" and details["consumed"] is True
    assert details["closed_by"] == "stopped"
    # the job's own query for a record that may skip the hook finds none
    found = env.store.conn.execute(
        "SELECT id FROM pending WHERE work_id = ? AND action = 'launch' AND status = 'confirmed' "
        "AND COALESCE(json_extract(details, '$.consumed'), 0) = 0",
        (WORK_ID,),
    ).fetchall()
    assert found == []


# --- the other phases ----------------------------------------------------------------------------


def test_a_pending_start_is_rejected_as_reject_does(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = stop_env(monkeypatch, fakes, tmp_path, phase="pending")
    pid = open_record(env, "start", event="started")
    code, out = stop(env, capsys)
    assert code == 0 and out["stopped"] is False and out["claim_released"] is True
    assert status_of(env, pid) == "rejected"
    row = env.row()
    assert row is not None and row["phase"] == "failed" and row["restore_state"] == "done"
    assert len(releases(env)) == 1 and "--failed" not in releases(env)[0].argv


@pytest.mark.parametrize("held", [True, False])
def test_a_merged_item_with_outstanding_cleanup_gets_its_claim_released(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    held: bool,
) -> None:
    env = stop_env(
        monkeypatch,
        fakes,
        tmp_path,
        phase="merged",
        cleanup_claim="held" if held else "released",
        cleanup_teardown="refused" if not held else "pending",
    )
    seed_attention(env, "teardown_refused", "rule_failed", "pr_idle")
    code, out = stop(env, capsys)
    assert code == 0 and out["claim_released"] is held
    row = env.row()
    assert row is not None and row["phase"] == "merged"
    assert row["cleanup_claim"] == "released" and row["cleanup_teardown"] != "done"
    assert attention(env) == ["pr_idle"]  # teardown_refused and rule_failed are cleared
    assert cancels(env) == [] and len(releases(env)) == (1 if held else 0)


def test_a_merged_item_with_nothing_outstanding_is_not_active(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = stop_env(
        monkeypatch,
        fakes,
        tmp_path,
        phase="merged",
        cleanup_claim="released",
        cleanup_teardown="done",
    )
    code, out = stop(env, capsys)
    assert code == 20 and out["error"]["reason"] == "not_active"


@pytest.mark.parametrize("name", ["merged", "failed"])
def test_a_dismissal_needs_a_human_actor(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    name: str,
) -> None:
    env = stop_env(monkeypatch, fakes, tmp_path, phase=name, cleanup_claim="held")
    code, out = stop(env, capsys, actor="auto:cron")
    assert code == 2 and out["error"]["reason"] == "human_only"
    assert phase(env) == name and releases(env) == []


def test_a_failed_item_is_dismissed_to_stopped_with_every_attention_cleared(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = stop_env(monkeypatch, fakes, tmp_path, phase="failed", cleanup_claim="released")
    seed_attention(env, "restore_failed", "teardown_refused")
    code, out = stop(env, capsys)
    assert code == 0 and out["work"]["phase"] == "stopped" and out["stopped"] is True
    assert attention(env) == []  # a dismissal clears every reason, teardown_refused too
    assert cancels(env) == [] and env.fakes.calls("ticketctl") == []


def test_a_pending_answer_of_a_failed_item_is_dropped_by_the_dismissal(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = stop_env(
        monkeypatch, fakes, tmp_path, phase="failed", cleanup_claim="released", pending_answer="x"
    )
    assert stop(env, capsys)[0] == 0
    row = env.row()
    assert row is not None and row["pending_answer"] is None


def test_an_applying_item_is_repairs_unless_repair_marked_it(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = stop_env(monkeypatch, fakes, tmp_path, phase="applying", job=None)
    code, out = stop(env, capsys)
    assert code == 20 and out["error"]["reason"] == "not_active"
    assert phase(env) == "applying" and releases(env) == []


@pytest.mark.parametrize("code_name", ["agent_ran", "agent_unknown"])
def test_a_marked_applying_item_has_a_human_exit(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    code_name: str,
) -> None:
    env = stop_env(monkeypatch, fakes, tmp_path, phase="applying", agent=False)
    with env.store.transaction() as conn:
        workstore.update_item(conn, WORK_ID, job=None)
        attention_store.set_attention(
            conn,
            WORK_ID,
            "sync_failed",
            {"step": "repair", "code": code_name},
            actor="auto:t",
            state_dir=env.state_dir,
        )
    # an agent that was torn down is permanently unknown: adoption cannot decide
    env.fakes.fail_exit("agent-spawn", 12, "list", first=True)
    code, out = stop(env, capsys, actor="auto:cron")
    assert code == 2 and out["error"]["reason"] == "human_only"
    code, out = stop(env, capsys)
    assert code == 0, out
    assert out["work"]["phase"] == "stopped" and out["claim_released"] is True
    assert attention(env) == []  # the repair mark is gone with the rest
    assert writes(env) == []  # the ticket is left as it is: a run that happened is not undone


def test_a_marked_applying_item_with_a_live_agent_still_refuses(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = stop_env(monkeypatch, fakes, tmp_path, phase="applying")
    with env.store.transaction() as conn:
        workstore.update_item(conn, WORK_ID, job=None)
        attention_store.set_attention(
            conn,
            WORK_ID,
            "sync_failed",
            {"step": "repair", "code": "agent_ran"},
            actor="auto:t",
            state_dir=env.state_dir,
        )
    agent_status(env, "live")
    code, out = stop(env, capsys)
    assert code == 20 and out["error"]["reason"] == "live"
    assert phase(env) == "applying"


def test_an_unknown_key_is_exit_10(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = stop_env(monkeypatch, fakes, tmp_path)
    code, out = stop(env, capsys, key="OTHER-9")
    assert code == 10 and out["error"]["code"] == "not_found"
    code, out = stop(env, capsys, key="not a key")
    assert code == 2


def test_the_stopped_rule_is_prepared_by_the_fixture(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = stop_env(monkeypatch, fakes, tmp_path, rule=STOPPED_AUTO)
    prime_rule(env)
    assert "stopped:" in Path(env.cfg).read_text(encoding="utf-8")
