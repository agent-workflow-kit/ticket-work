"""Confirm races, as process tests: real child processes (recorded handles, signaled only by their
own PID) that wait on the ticket lease while the test holds it, so every outcome is the one the
lease ordering allows: whoever gets the lease second reads the record again and finds what the
first one did."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.fakes import FakeTools
from tests.helpers import isolated_env
from tests.pendfix import (
    ask_env,
    far_expiry,
    finish,
    make_pending,
    popen,
    reap_spawned,
    wait_blocked,
)
from tests.startfix import KEY, WORK_ID, StartEnv
from ticket_work import pending
from ticket_work.claims import Claims
from ticket_work.gateway import Gateway
from ticket_work.leases import Lease, Leases


@pytest.fixture(autouse=True)
def _reap() -> Iterator[None]:
    yield
    reap_spawned()


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    return ask_env(monkeypatch, fakes, tmp_path)


def hold(env: StartEnv) -> Lease:
    return Leases(env.store).acquire("ticket", WORK_ID, timeout=0.0)


def writes(env: StartEnv) -> int:
    return len([c for c in env.calls("ticketctl", "transition") if "--yes" in c.argv])


def jobs_added(env: StartEnv) -> int:
    return len([c for c in env.calls("jobsctl", "add") if "--dry-run" not in c.argv])


def result(outcome: tuple[int, str, str]) -> tuple[int, dict[str, object]]:
    code, out, err = outcome
    return code, json.loads(out or err)


def reason_of(body: dict[str, object]) -> object:
    error = body.get("error")
    assert isinstance(error, dict)
    return error.get("reason")


def started_once(env: StartEnv, pid: str) -> None:
    assert [p["status"] for p in env.pending()] == ["confirmed"]
    row = env.row()
    assert row is not None and row["phase"] == "starting" and row["cleanup_claim"] == "held"
    assert writes(env) == 1 and jobs_added(env) == 1
    assert env.calls("ticket-queue", "release") == []
    assert [r["result"] for r in env.audit() if r["action"] == "pending_confirm"] == [
        "attempted",
        "ok",
    ]
    _ = pid


def test_two_confirms_apply_the_start_once(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    far_expiry(env, pid)
    with hold(env):
        first = popen(env, "confirm", "--yes", pid)
        second = popen(env, "confirm", "--yes", pid)
        wait_blocked(first, second)
    outcomes = [result(finish(first)), result(finish(second))]
    assert sorted(code for code, _ in outcomes) == [0, 20]
    loser = next(body for code, body in outcomes if code == 20)
    assert reason_of(loser) == "not_pending"
    started_once(env, pid)


def test_confirm_against_a_sweep_that_expired_the_record_first(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    far_expiry(env, pid)
    gateway = Gateway(env={**isolated_env(env.tmp_path), "PATH": str(env.fakes.bin)})
    claims = Claims(gateway, env.state_dir, env.holder, actor="auto:sync")
    penv = pending.PendingEnv(env.store, claims, env.state_dir, "auto:sync")
    with hold(env) as lease:
        child = popen(env, "confirm", "--yes", pid)
        wait_blocked(child)
        # the expiry the sweep makes while the confirm waits for the lease
        env.store.conn.execute(
            "UPDATE pending SET expires = '2000-01-01T00:00:00Z' WHERE id = ?", (pid,)
        )
        env.store.conn.commit()
        assert pending.expire_record(penv, lease, pid) == "expired"
    code, body = result(finish(child))
    assert code == 20 and reason_of(body) == "not_pending"
    assert writes(env) == 0 and jobs_added(env) == 0
    row = env.row()
    assert row is not None and row["phase"] == "failed" and row["cleanup_claim"] == "released"
    assert len(env.calls("ticket-queue", "release")) == 1  # the sweep's, not a second one


def test_confirm_finds_a_record_that_expired_while_it_waited(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    far_expiry(env, pid)
    with hold(env):
        child = popen(env, "confirm", "--yes", pid)
        wait_blocked(child)
        env.store.conn.execute(
            "UPDATE pending SET expires = '2000-01-01T00:00:00Z' WHERE id = ?", (pid,)
        )
        env.store.conn.commit()
    code, body = result(finish(child))
    assert code == 20 and reason_of(body) == "expired"
    assert [p["status"] for p in env.pending()] == ["expired"]
    assert writes(env) == 0 and jobs_added(env) == 0
    row = env.row()
    assert row is not None and row["phase"] == "failed" and row["cleanup_claim"] == "released"
    assert len(env.calls("ticket-queue", "release")) == 1


def test_confirm_and_reject_race_ends_in_one_consistent_state(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    far_expiry(env, pid)
    with hold(env):
        confirming = popen(env, "confirm", "--yes", pid)
        rejecting = popen(env, "reject", "--yes", pid)
        wait_blocked(confirming, rejecting)
    confirmed_code, confirmed = result(finish(confirming))
    rejected_code, rejected = result(finish(rejecting))
    assert sorted([confirmed_code, rejected_code]) == [0, 20]
    status = env.pending()[0]["status"]
    row = env.row()
    assert row is not None
    if confirmed_code == 0:
        assert status == "confirmed" and reason_of(rejected) == "not_pending"
        started_once(env, pid)
    else:
        assert status == "rejected" and reason_of(confirmed) == "not_pending"
        assert row["phase"] == "failed" and row["cleanup_claim"] == "released"
        assert writes(env) == 0 and jobs_added(env) == 0
        assert len(env.calls("ticket-queue", "release")) == 1


def test_confirm_and_a_concurrent_start_of_the_same_ticket_apply_once(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    far_expiry(env, pid)
    with hold(env):
        confirming = popen(env, "confirm", "--yes", pid)
        starting = popen(env, "start", "--yes", f"main:{KEY}")
        wait_blocked(confirming, starting)
    confirmed_code, _ = result(finish(confirming))
    start_code, started = result(finish(starting))
    assert confirmed_code == 0 and start_code == 20
    assert reason_of(started) == "already_started"
    started_once(env, pid)


def test_a_confirm_killed_while_holding_the_lease_does_not_block_the_next_one(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    far_expiry(env, pid)
    env.fakes.crash("after", "ticketctl", "get", argv_has=("--fields",), first=True)
    code, _, _ = finish(popen(env, "confirm", "--yes", pid))
    assert code == -9  # SIGKILL, with the ticket lease row still in the table
    assert env.store.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 1
    env.fakes.reset_rules()
    env.prime(claim_renewed=True)
    code, body = result(finish(popen(env, "confirm", "--yes", pid)))
    assert code == 0 and body["pending"]["status"] == "confirmed"  # type: ignore[index]
    assert writes(env) == 1
