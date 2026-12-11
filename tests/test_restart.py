"""Restart of a ``stopped`` or ``failed`` item through the start flow (docs/interface.md, Re-adopt
and restart): the run is reset, the agent is kept, and what the ended run left behind (a resume
answer, a confirmed launch record) approves nothing of the new one."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest

from tests.fakes import FakeTools
from tests.startfix import KEY, WORK_ID, StartEnv
from tests.stopfix import cancels, phase, releases, stop, stop_env
from ticket_work import workstore


def confirmed_launch(env: StartEnv, *, job_id: str = "jb-aaaaaaaa") -> str:
    with env.store.transaction() as conn:
        pid = workstore.insert_pending(
            conn,
            WORK_ID,
            action="launch",
            actor="human:t",
            summary="Launch needs a decision",
            expires_in=timedelta(days=7),
            plan_sha256={},
            launch_sha256="a" * 64,
            details={"job_id": job_id, "attempt": 2},
            escalated_by="pre-launch",
        )
        workstore.update_pending(conn, pid, status="confirmed", resolved="2026-12-07T12:00:00Z")
    return pid


def consumed(env: StartEnv, pid: str) -> bool:
    row = next(p for p in env.pending() if p["id"] == pid)
    return bool(json.loads(row["details"]).get("consumed"))


def test_a_stopped_item_restarts_with_a_new_run_and_the_same_agent(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = stop_env(monkeypatch, fakes, tmp_path)
    old = env.row()
    assert old is not None
    assert stop(env, capsys)[0] == 0
    assert phase(env) == "stopped"
    env.prime()
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 0, out
    row = env.row()
    assert row is not None and row["phase"] == "starting"
    assert row["run_token"] not in (None, old["run_token"])
    assert json.loads(row["agent"])["id"] == "ag-abcdefgh"  # kept: the job resumes it
    assert row["cleanup_claim"] == "held" and row["restore_state"] == "none"
    started = env.store.conn.execute(
        "SELECT COUNT(*) FROM events WHERE event = 'started'"
    ).fetchone()
    assert started == (1,)  # the old run's started event had another key: there is one here
    assert len([c for c in env.calls("jobsctl", "add") if "--dry-run" not in c.argv]) == 1


@pytest.mark.parametrize("name", ["failed", "stopped"])
def test_a_restart_drops_what_the_ended_run_left_for_the_next_one(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    name: str,
) -> None:
    env = stop_env(
        monkeypatch,
        fakes,
        tmp_path,
        phase=name,
        cleanup_claim="released",
        pending_answer="answer of the ended run",
    )
    pid = confirmed_launch(env)
    env.prime()
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 0, out
    row = env.row()
    assert row is not None and row["pending_answer"] is None
    assert consumed(env, pid)
    assert cancels(env) == [] and releases(env) == []


def test_the_restore_flow_drops_a_resume_answer_with_the_job_that_will_never_run(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    from tests.restorefix import live, restore_direct, revert_plans, seed_item
    from tests.startfix import make_env

    env = make_env(monkeypatch, fakes, tmp_path)
    seed_item(env, pending_answer="an answer for a job that never ran")
    live(env)
    revert_plans(env)
    assert restore_direct(env).state == "done"
    row = env.row()
    assert row is not None and row["phase"] == "failed" and row["pending_answer"] is None
