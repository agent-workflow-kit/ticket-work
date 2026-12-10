"""Review round 1 of the pending records: restarts, re-check refusals, stored-detail checks, the
expiry boundary, the sweep's error handling and the dry runs."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.fakes import FakeTools
from tests.helpers import isolated_env
from tests.jobfix import RecordingRestorer
from tests.pendfix import (
    SHA_NEW,
    ask_env,
    confirm,
    make_pending,
    reject,
    run,
    ticket_doc,
)
from tests.startfix import KEY, NOW, WORK_ID, StartEnv, plan_doc
from ticket_work import durations, pending, pendingcmd, workstore
from ticket_work.claims import ClaimError, Claims
from ticket_work.gateway import Gateway
from ticket_work.leases import Leases
from ticket_work.start import Candidate, Failure, Start
from ticket_work.statedir import StateError


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    return ask_env(monkeypatch, fakes, tmp_path)


def later(monkeypatch: pytest.MonkeyPatch, **delta: float) -> None:
    moment = NOW + timedelta(**delta)
    monkeypatch.setattr(durations, "now", lambda: moment)


def plain_releases(env: StartEnv) -> list[Any]:
    return env.calls("ticket-queue", "release")


def transition_writes(env: StartEnv) -> list[Any]:
    return [c for c in env.calls("ticketctl", "transition") if "--yes" in c.argv]


def sweeper(env: StartEnv, leases: Leases | None = None) -> tuple[pending.PendingEnv, Leases]:
    gateway = Gateway(env={**isolated_env(env.tmp_path), "PATH": str(env.fakes.bin)})
    claims = Claims(gateway, env.state_dir, env.holder, actor="auto:sync")
    return pending.PendingEnv(env.store, claims, env.state_dir, "auto:sync"), leases or Leases(
        env.store
    )


def add_record(env: StartEnv, action: str, work_id: str = WORK_ID) -> str:
    env.store.conn.execute("PRAGMA foreign_keys = OFF")  # a record of an item this test never made
    with env.store.transaction() as conn:
        return workstore.insert_pending(
            conn,
            work_id,
            action=action,
            actor="auto:cron",
            summary="a record",
            expires_in=timedelta(days=7),
            plan_sha256={},
            launch_sha256=None,
            details={},
            event="pr_merged" if action == "transition" else None,
            rule="r",
        )


def details_of(env: StartEnv, pid: str) -> dict[str, Any]:
    return json.loads(next(p["details"] for p in env.pending() if p["id"] == pid))


def set_details(env: StartEnv, pid: str, **changes: Any) -> None:
    details = details_of(env, pid)
    for name, value in changes.items():
        if value is None:
            details.pop(name, None)
        else:
            details[name] = value
    env.store.conn.execute(
        "UPDATE pending SET details = ? WHERE id = ?", (json.dumps(details), pid)
    )
    env.store.conn.commit()


# --- item 1: a restart stays a restart ----------------------------------------------------------


def test_a_pending_restart_is_confirmed_as_a_restart(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    first = make_pending(env, capsys)
    assert reject(env, capsys, first)[0] == 0  # the item is now failed: the next start restarts it
    env.fakes.reset_rules()
    env.prime()
    pid = make_pending(env, capsys)
    assert details_of(env, pid)["restart"] is True
    # the ticket moved to the status the start would set: only a restart passes that
    env.fakes.respond("ticketctl", "get", payload=ticket_doc(status="In Progress"), first=True)
    env.fakes.respond(
        "ticketctl",
        "transition",
        payload=plan_doc("transition", [], "e" * 64),
        argv_has=("--dry-run",),
        first=True,
    )
    code, out = confirm(env, capsys, pid)
    assert code == 0, out
    assert out["pending"]["status"] == "confirmed"


def test_a_start_that_is_not_a_restart_stores_no_restart_flag(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    make_pending(env, capsys)
    assert "restart" not in json.loads(env.pending()[0]["details"])


# --- items 11 and 12: stored details are checked -------------------------------------------------


@pytest.mark.parametrize("value", [None, "yes", 1])
def test_a_missing_or_malformed_unattended_flag_is_state_corrupt(
    env: StartEnv, capsys: pytest.CaptureFixture[str], value: Any
) -> None:
    pid = make_pending(env, capsys)
    set_details(env, pid, unattended=value)
    code, out = run(env, capsys, "confirm", "--yes", pid, schema=False)
    assert code == 1 and out["error"]["reason"] == "state_corrupt"
    assert [p["status"] for p in env.pending()] == ["open"] and transition_writes(env) == []


def test_a_malformed_restart_flag_is_state_corrupt(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    set_details(env, pid, restart="yes")
    code, out = run(env, capsys, "confirm", "--yes", pid, schema=False)
    assert code == 1 and out["error"]["reason"] == "state_corrupt"
    assert transition_writes(env) == []


def test_garbage_plan_hashes_are_state_corrupt_not_a_traceback(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    env.store.conn.execute("UPDATE pending SET plan_sha256 = 'not json' WHERE id = ?", (pid,))
    env.store.conn.commit()
    code, out = run(env, capsys, "confirm", "--yes", pid, schema=False)
    assert code == 1 and out["error"]["reason"] == "state_corrupt"
    assert [p["status"] for p in env.pending()] == ["open"] and transition_writes(env) == []


# --- item 13: start-by ids ----------------------------------------------------------------------


def test_a_caller_supplied_start_by_id_is_dropped(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    code, _ = run(
        env,
        capsys,
        "confirm",
        "--yes",
        "--decision-id",
        "start-by:human:forged",
        "--decision-id",
        "other",
        pid,
    )
    assert code == 0
    argv = transition_writes(env)[0].argv
    ids = [a for a in argv if a.startswith("--decision-id=")]
    assert "--decision-id=start-by:auto:cron" in ids and "--decision-id=other" in ids
    assert not [i for i in ids if "forged" in i]


# --- items 6 and 17: only the permanent refusals reject ------------------------------------------


@pytest.mark.parametrize("reason", ["already_started", "job_key_taken", "sprint_closed"])
def test_any_other_exit_20_of_the_recheck_leaves_everything_as_it_is(
    monkeypatch: pytest.MonkeyPatch, env: StartEnv, capsys: pytest.CaptureFixture[str], reason: str
) -> None:
    pid = make_pending(env, capsys)

    def refuse(self: Start, cand: Candidate) -> Any:
        raise Failure.own(20, "refused", "refused by a live check", reason=reason)

    monkeypatch.setattr(Start, "evaluate", refuse)
    code, out = confirm(env, capsys, pid)
    assert code == 20 and out["error"]["reason"] == reason
    assert [p["status"] for p in env.pending()] == ["open"]
    row = env.row()
    assert row is not None and row["phase"] == "pending" and row["cleanup_claim"] == "held"
    assert plain_releases(env) == [] and transition_writes(env) == []


# --- item 7: an expired launch record ------------------------------------------------------------


def test_confirm_of_an_expired_launch_record_expires_it_and_cancels_the_job(
    monkeypatch: pytest.MonkeyPatch, env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.start(capsys, "--yes", f"main:{KEY}")
    env.customize(monkeypatch, restorer=RecordingRestorer())
    record = add_record(env, "launch")
    later(monkeypatch, days=8)
    code, out = confirm(env, capsys, record)
    assert code == 20 and out["error"]["reason"] == "expired"
    assert [p["status"] for p in env.pending() if p["id"] == record] == ["expired"]
    assert len(env.calls("jobsctl", "cancel")) == 1
    code, out = reject(env, capsys, record)  # a second call finds it closed
    assert code == 20 and out["error"]["reason"] == "not_pending"


# --- item 10: a --yes confirm never applies a re-plan the human did not see ----------------------


def test_a_stale_first_write_with_a_changed_replan_is_a_new_record_even_with_yes(
    monkeypatch: pytest.MonkeyPatch, env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys, actor="human:t")
    env.customize(monkeypatch, tty=True)
    env.fakes.fail_error(
        "ticketctl",
        20,
        "stale_ticket",
        "moved",
        "transition",
        argv_has=("--yes",),
        first=True,
        reason="stale_ticket",
    )
    env.fakes.respond(
        "ticketctl",
        "transition",
        payload=plan_doc(
            "transition",
            [
                {"kind": "assign", "account": "me"},
                {"kind": "transition", "transition_id": "41", "to": "In Progress"},
            ],
            SHA_NEW,
        ),
        argv_has=("--dry-run",),
        nth=2,
        first=True,
    )
    code, out = confirm(env, capsys, pid)
    assert code == 13, out
    assert out["pending"]["status"] == "rejected" and out["new_pending"]["status"] == "open"
    assert out["pending"]["details"]["superseded_by"] == out["new_pending"]["id"]
    assert out["new_pending"]["plan_sha256"] != out["pending"]["plan_sha256"]
    assert len(transition_writes(env)) == 1  # the one that failed; the new plan was not sent
    row = env.row()
    assert row is not None and row["phase"] == "pending" and row["cleanup_claim"] == "held"


# --- item 15: the expiry boundary ----------------------------------------------------------------


def test_a_record_is_open_at_its_expiry_and_expired_one_second_later(
    monkeypatch: pytest.MonkeyPatch, env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    make_pending(env, capsys)
    penv, leases = sweeper(env)
    later(monkeypatch, hours=24)
    assert (
        pending.is_past("2026-12-08T12:00:00Z", "2026-12-07T12:00:00Z", "2026-12-08T12:00:00Z")
        is False
    )
    assert pending.expire_due(penv, leases).expired == []
    assert [r["status"] for r in run(env, capsys, "pending")[1]["items"]] == ["open"]
    later(monkeypatch, hours=24, seconds=1)
    assert pending.is_past("2026-12-08T12:00:00Z", "2026-12-07T12:00:00Z", "2026-12-08T12:00:01Z")
    assert run(env, capsys, "pending")[1]["items"] == []
    assert [r["status"] for r in run(env, capsys, "pending", "--all")[1]["items"]] == ["expired"]
    assert len(pending.expire_due(penv, leases).expired) == 1


def test_confirm_at_the_expiry_second_is_accepted(
    monkeypatch: pytest.MonkeyPatch, env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    later(monkeypatch, hours=24)
    assert confirm(env, capsys, pid)[0] == 0


def test_confirm_one_second_after_the_expiry_is_expired(
    monkeypatch: pytest.MonkeyPatch, env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    later(monkeypatch, hours=24, seconds=1)
    code, out = confirm(env, capsys, pid)
    assert code == 20 and out["error"]["reason"] == "expired"


# --- items 8 and 16: the sweep survives a failing record -----------------------------------------


class _FailingLeases(Leases):
    """Raises a non-busy error for one work id."""

    def __init__(self, store: Any, bad: str) -> None:
        super().__init__(store)
        self.bad = bad

    def acquire(self, kind: str, key: str, **kwargs: Any) -> Any:
        if key == self.bad:
            raise StateError("lease_failed", "no lease")
        return super().acquire(kind, key, **kwargs)


def test_a_lease_error_is_reported_and_the_other_records_still_expire(
    monkeypatch: pytest.MonkeyPatch, env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    bad = add_record(env, "transition", "main:ZZ-1")
    penv, _ = sweeper(env)
    later(monkeypatch, days=8)
    report = pending.expire_due(penv, _FailingLeases(env.store, "main:ZZ-1"))
    assert report.errors == [(bad, "lease_failed")] and report.expired == [pid]
    assert report.skipped == []


def test_a_record_that_raises_does_not_stop_the_sweep(
    monkeypatch: pytest.MonkeyPatch, env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    bad = add_record(env, "transition", "main:ZZ-1")
    penv, leases = sweeper(env)
    later(monkeypatch, days=8)
    real = pending.expire_record

    def flaky(e: pending.PendingEnv, lease: Any, pending_id: str) -> str:
        if pending_id == bad:
            raise ClaimError("bad claim argument")
        return real(e, lease, pending_id)

    monkeypatch.setattr(pending, "expire_record", flaky)
    report = pending.expire_due(penv, leases)
    assert report.errors == [(bad, "failed")] and report.expired == [pid]


def test_a_busy_lease_is_skipped_without_an_error(
    monkeypatch: pytest.MonkeyPatch, env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    make_pending(env, capsys)
    penv, leases = sweeper(env)
    later(monkeypatch, hours=25)
    with leases.acquire("ticket", WORK_ID, timeout=0.0):
        report = pending.expire_due(penv, leases)
    assert report.errors == [] and report.skipped == [(WORK_ID, "lease_held")]


# --- item 18: dry runs change nothing ------------------------------------------------------------


def _tables(env: StartEnv) -> list[Any]:
    conn = env.store.conn
    return [
        conn.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall()  # noqa: S608
        for t in ("pending", "work_items")
    ]


def _forbid(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a dry run must not end a record")

    for module, name in ((pendingcmd, "end_start"), (pendingcmd, "drop_record")):
        monkeypatch.setattr(module, name, boom)
    monkeypatch.setattr(pending, "end_start", boom)


@pytest.mark.parametrize("command", ["reject", "confirm"])
def test_a_dry_run_ends_nothing_and_leaves_rows_and_claim_alone(
    monkeypatch: pytest.MonkeyPatch,
    env: StartEnv,
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    pid = make_pending(env, capsys)
    before = _tables(env)
    releases = len(plain_releases(env))
    claims = len(env.calls("ticket-queue", "claim"))
    _forbid(monkeypatch)
    code, out = run(env, capsys, command, "--dry-run", "--yes", pid)
    assert code == 0 and out["pending"]["status"] == "open"
    assert _tables(env) == before
    assert len(plain_releases(env)) == releases
    assert len(env.calls("ticket-queue", "claim")) == claims
    assert transition_writes(env) == []
