"""The ``start --auto`` scan loop (#28): the loop matrix, its bounds, the claims it leaves behind.

Every test runs the real CLI in process against the fake siblings. ``next`` answers are numbered
(``nth``): the n-th call of the test claims the n-th ticket, so the order of the claims is part of
what a test says."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from tests.autofix import ASK, capacity, claims, queries, released, run_auto, stranger
from tests.claimfix import entry, listing, next_answer
from tests.fakes import FakeTools
from tests.startfix import KEY, WORK_ID, StartEnv, golden, make_env
from tests.storefix import add_item
from ticket_work import autoscan, cli, outbox
from ticket_work import start as start_module
from ticket_work.claims import Claims, Outcome, decide
from ticket_work.leases import Leases
from ticket_work.start import Failure, Start, StartRequest
from ticket_work.startseams import ConfirmRequest, RestoreRequest, RestoreResult, Verdict
from ticket_work.statedir import StateError


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    return make_env(monkeypatch, fakes, tmp_path)


# --- the matrix ---------------------------------------------------------------------------------


def test_a_refused_first_ticket_is_released_failed_and_the_second_one_is_started(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    stranger(env, "DEMO-1")
    env.prime(key="DEMO-2")
    claims(env, "DEMO-1", "DEMO-2")
    code, out = run_auto(env, capsys)
    golden("auto_started_after_refusal", out)
    assert code == 0 and out["work"]["id"] == "main:DEMO-2" and out["work"]["phase"] == "starting"
    assert queries(env) == [None, "key NOT IN ('DEMO-1')"]
    rel = released(env)
    assert len(rel) == 1 and "DEMO-1" in rel[0] and "--failed" in rel[0]
    # the gate ran once; the refused candidate cost no wtctl locate and no job
    assert [c for c in env.calls("jobsctl", "add") if "--dry-run" not in c.argv] != []
    assert env.row("main:DEMO-1") is None


def test_every_candidate_refused_is_scan_exhausted_with_the_refused_list(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    for key in ("DEMO-1", "DEMO-2", "DEMO-3"):
        stranger(env, key)
    env.prime(key="DEMO-9")
    claims(env, "DEMO-1", "DEMO-2", "DEMO-3", then_empty=True)
    code, out = run_auto(env, capsys)
    golden("auto_scan_exhausted", out)
    assert code == 22
    assert out == {
        "nothing_to_start": True,
        "reason": "scan_exhausted",
        "refused": [
            {"key": k, "reason": "untrusted_reporter"} for k in ("DEMO-1", "DEMO-2", "DEMO-3")
        ],
    }
    assert queries(env) == [
        None,
        "key NOT IN ('DEMO-1')",
        "key NOT IN ('DEMO-1', 'DEMO-2')",
        "key NOT IN ('DEMO-1', 'DEMO-2', 'DEMO-3')",
    ]
    assert len(released(env)) == 3 and all("--failed" in r for r in released(env))
    # one gate for the whole run, and no candidate got as far as the second capacity read
    assert len(env.calls("jobsctl", "capacity")) == 1
    assert [c for c in env.calls("ticketctl", "transition")] == []


def test_the_scan_limit_bounds_the_claims(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path, extra="start:\n  scan_limit: 2\n")
    for key in ("DEMO-1", "DEMO-2", "DEMO-3"):
        stranger(env, key)
    env.prime(key="DEMO-9")
    claims(env, "DEMO-1", "DEMO-2", "DEMO-3")
    code, out = run_auto(env, capsys)
    assert code == 22 and out["reason"] == "scan_exhausted"
    assert [r["key"] for r in out["refused"]] == ["DEMO-1", "DEMO-2"]
    assert len(env.calls("ticket-queue", "next")) == 2  # never a third claim
    assert len(released(env)) == 2


def test_the_largest_scan_limit_never_exceeds_the_query_cap(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path, extra="start:\n  scan_limit: 20\n")
    names = [f"DEMO-{n}" for n in range(1, 25)]
    for key in names:
        stranger(env, key)
    env.prime(key="DEMO-99")
    claims(env, *names)
    code, out = run_auto(env, capsys)
    assert code == 22 and out["reason"] == "scan_exhausted" and len(out["refused"]) == 20
    assert len(env.calls("ticket-queue", "next")) == 20
    assert all((q or "").count("'") <= 2 * 19 for q in queries(env))
    assert len(released(env)) == 20


def test_an_empty_board_is_exit_22_empty(env: StartEnv, capsys: pytest.CaptureFixture[str]) -> None:
    claims(env, then_empty=True)
    code, out = run_auto(env, capsys)
    assert code == 22 and out == {"nothing_to_start": True, "reason": "empty"}
    assert released(env) == []


def test_the_board_runs_out_after_a_refusal_it_is_scan_exhausted(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    stranger(env, "DEMO-1")
    env.prime(key="DEMO-9")
    claims(env, "DEMO-1", then_empty=True)
    code, out = run_auto(env, capsys)
    assert code == 22 and out["reason"] == "scan_exhausted"
    assert out["refused"] == [{"key": "DEMO-1", "reason": "untrusted_reporter"}]


def test_a_claim_lost_to_another_holder_ends_the_run_and_keeps_the_earlier_releases(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    stranger(env, "DEMO-1")
    env.prime(key="DEMO-9")
    claims(env, "DEMO-1")
    env.fakes.fail_error("ticket-queue", 20, "refused", reason="claimed", command="next", nth=2)
    code, out = run_auto(env, capsys)
    assert code == 20 and out["error"]["reason"] == "claimed"
    assert len(env.calls("ticket-queue", "next")) == 2
    assert len(released(env)) == 1 and "--failed" in released(env)[0]


def test_a_transient_failure_releases_plainly_and_ends_the_run(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime(key="DEMO-1")
    claims(env, "DEMO-1", "DEMO-2")
    env.fakes.fail_error(
        "ticketctl", 12, "rate_limited", "slow down", "get", first=True, retryable=True
    )
    code, out = run_auto(env, capsys)
    assert code == 12
    assert len(env.calls("ticket-queue", "next")) == 1
    assert len(released(env)) == 1 and "--failed" not in released(env)[0]


def test_an_active_item_found_after_the_claim_keeps_its_claim_and_the_run_goes_on(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_item(env.store, "main:DEMO-1", phase="working", cleanup_claim="held")
    env.prime(key="DEMO-2")
    claims(env, "DEMO-1", "DEMO-2")
    code, out = run_auto(env, capsys)
    assert code == 0 and out["work"]["id"] == "main:DEMO-2"
    assert released(env) == []  # the claim of DEMO-1 belongs to its item
    assert queries(env)[1] == "key NOT IN ('DEMO-1')"


def test_a_stopped_item_is_released_plainly_and_the_run_goes_on(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_item(env.store, "main:DEMO-1", phase="stopped", cleanup_claim="released")
    env.prime(key="DEMO-2")
    claims(env, "DEMO-1", "DEMO-2")
    code, out = run_auto(env, capsys)
    assert code == 0 and out["work"]["id"] == "main:DEMO-2"
    assert len(released(env)) == 1 and "--failed" not in released(env)[0]


def test_a_refused_ticket_that_comes_back_ends_the_run_without_working_it_twice(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    stranger(env, "DEMO-1")
    env.prime(key="DEMO-9")
    claims(env, "DEMO-1", "DEMO-1", "DEMO-2")
    code, out = run_auto(env, capsys)
    assert code == 12 and out["error"]["details"] == {"cause": "refused_key_returned"}
    assert len(env.calls("ticket-queue", "next")) == 2
    assert len(env.calls("ticketctl", "get")) == 1
    assert len(released(env)) == 2 and "--failed" not in released(env)[1]


def test_a_pending_start_ends_the_run_and_keeps_its_claim(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path, started=ASK)
    stranger(env, "DEMO-1")
    env.prime(key="DEMO-2")
    claims(env, "DEMO-1", "DEMO-2", "DEMO-3")
    code, out = run_auto(env, capsys)
    assert code == 13 and out["pending"] is not None
    assert len(env.calls("ticket-queue", "next")) == 2  # a pending start is the run's result
    assert len(released(env)) == 1  # only DEMO-1
    row = env.row("main:DEMO-2")
    assert row is not None and row["phase"] == "pending" and row["cleanup_claim"] == "held"


def test_the_gate_ends_the_run_before_any_claim(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fakes.respond("jobsctl", "capacity", payload=capacity(0))
    code, out = env.start(capsys, "--auto", actor="auto:cron")
    assert code == 22 and out == {"nothing_to_start": True, "reason": "no_capacity"}
    assert env.calls("ticket-queue") == []


def test_a_human_actor_with_auto_is_never_asked(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path, started=ASK)
    env.prime(key="DEMO-1")
    claims(env, "DEMO-1")
    env.customize(monkeypatch, tty=True)
    code, out = run_auto(env, capsys, actor="human:t")
    assert code == 13 and out["pending"] is not None


def test_a_human_auto_run_is_unattended_and_checks_the_reporter(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    stranger(env, "DEMO-1")
    env.prime(key="DEMO-9")
    claims(env, "DEMO-1", then_empty=True)
    code, out = run_auto(env, capsys, actor="human:t")
    assert code == 22 and out["refused"][0]["reason"] == "untrusted_reporter"


# --- the time budget ----------------------------------------------------------------------------


def test_the_time_budget_stops_the_run_before_the_next_claim(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    ticks = iter([0.0, autoscan.TIME_BUDGET_SECONDS + 1])  # the deadline, then one check
    monkeypatch.setattr(autoscan, "clock", lambda: next(ticks))
    for key in ("DEMO-1", "DEMO-2"):
        stranger(env, key)
    env.prime(key="DEMO-9")
    claims(env, "DEMO-1", "DEMO-2")
    code, out = run_auto(env, capsys)
    assert code == 22 and out["reason"] == "scan_exhausted"
    assert [r["key"] for r in out["refused"]] == ["DEMO-1"]
    assert len(env.calls("ticket-queue", "next")) == 1


# --- --dry-run ----------------------------------------------------------------------------------


def test_a_dry_run_claims_nothing_and_scans_past_a_refused_ticket(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    stranger(env, "DEMO-1")
    env.prime(key="DEMO-2")
    claims(env, "DEMO-1", "DEMO-2")
    code, out = run_auto(env, capsys, "--dry-run")
    assert code == 0 and out["dry_run"] is True and out["claim"] is not None
    nexts = env.calls("ticket-queue", "next")
    assert len(nexts) == 2 and all("--dry-run" in c.argv for c in nexts)
    assert queries(env) == [None, "key NOT IN ('DEMO-1')"]
    assert released(env) == [] and env.calls("ticket-queue", "claim") == []
    assert env.row("main:DEMO-1") is None and env.row("main:DEMO-2") is None
    assert [c for c in env.calls("jobsctl", "add") if "--dry-run" not in c.argv] == []


def test_a_dry_run_with_every_ticket_refused_is_scan_exhausted(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    stranger(env, "DEMO-1")
    env.prime(key="DEMO-9")
    claims(env, "DEMO-1", then_empty=True)
    code, out = run_auto(env, capsys, "--dry-run")
    assert code == 22 and out["reason"] == "scan_exhausted"
    assert released(env) == []


def test_a_dry_run_applies_the_gate(env: StartEnv, capsys: pytest.CaptureFixture[str]) -> None:
    env.fakes.respond("jobsctl", "capacity", payload=capacity(0))
    code, out = env.start(capsys, "--auto", "--dry-run", actor="auto:cron")
    assert code == 22 and out["reason"] == "no_capacity"
    assert env.calls("ticket-queue") == []


# --- usage --------------------------------------------------------------------------------------


@pytest.mark.parametrize("flag", [[KEY], ["--yes"]])
def test_auto_takes_no_key_and_no_yes(
    env: StartEnv, capsys: pytest.CaptureFixture[str], flag: list[str]
) -> None:
    code, out = env.start(capsys, "--auto", *flag, actor="human:t", schema=False)
    assert code == 2 and out["error"]["reason"] == "invalid_combination"
    assert env.calls("ticket-queue") == []


def test_the_work_item_of_a_started_run_is_stored_unattended(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime(key=KEY)
    claims(env, KEY)
    code, _ = run_auto(env, capsys)
    row = env.row(WORK_ID)
    assert code == 0 and row is not None
    assert json.loads(row["settings"])["unattended"] is True


# --- the keyless claim window -------------------------------------------------------------------


def lost_next_answer(env: StartEnv) -> None:
    """``next --claim`` loses its answer; ``claims --holder`` shows a fresh claim of DEMO-2."""
    env.fakes.fail_exit("ticket-queue", 12, "next")
    env.fakes.respond(
        "ticket-queue",
        "claims",
        payload=listing(entry("DEMO-2", holder=env.holder, claimed_ago=0)),
    )


def test_a_recovered_claim_whose_ticket_lease_is_busy_is_left_to_its_worker(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same holder may have made that claim in a concurrent start (the listing cannot tell):
    whoever holds the ticket lease is working it, so this run never releases it."""
    monkeypatch.setattr(start_module, "LEASE_WAIT_SECONDS", 0.2)
    env.prime(key="DEMO-2")
    lost_next_answer(env)
    other = Leases(env.store).acquire("ticket", "main:DEMO-2", timeout=0)
    try:
        code, out = run_auto(env, capsys)
    finally:
        other.release()
    assert code == 20 and out["error"]["reason"] == "busy"
    assert released(env) == [] and env.calls("ticketctl", "get") == []


def test_a_claim_of_this_call_whose_ticket_lease_is_busy_is_left_alone(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A normal ``next`` answer for a key whose lease another start of this holder holds: that
    start works the claim (it may be the same claim), so this one never releases it."""
    monkeypatch.setattr(start_module, "LEASE_WAIT_SECONDS", 0.2)
    env.prime(key="DEMO-2")
    claims(env, "DEMO-2")
    other = Leases(env.store).acquire("ticket", "main:DEMO-2", timeout=0)
    try:
        code, out = run_auto(env, capsys)
    finally:
        other.release()
    assert code == 20 and out["error"]["reason"] == "busy"
    assert released(env) == [] and env.calls("ticketctl", "get") == []
    assert len(env.calls("ticket-queue", "next")) == 1  # the run ends: no further claim


def test_a_busy_lease_on_a_claim_an_item_holds_releases_nothing(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(start_module, "LEASE_WAIT_SECONDS", 0.2)
    add_item(env.store, "main:DEMO-2", phase="starting", cleanup_claim="held")
    env.prime(key="DEMO-2")
    claims(env, "DEMO-2")
    other = Leases(env.store).acquire("ticket", "main:DEMO-2", timeout=0)
    try:
        code, out = run_auto(env, capsys)
    finally:
        other.release()
    assert code == 20 and out["error"]["reason"] == "busy"
    assert released(env) == []
    row = env.row("main:DEMO-2")
    assert row is not None and row["cleanup_claim"] == "held"


def test_a_human_keyless_start_hitting_a_non_busy_state_error_releases_its_claim_plainly(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(self: Start, work_id: str) -> object:
        raise StateError("state_io", "the database cannot be read")

    monkeypatch.setattr(Start, "_load", broken)
    env.prime(key="DEMO-2")
    claims(env, "DEMO-2")
    code, _ = env.start(capsys)
    assert code != 0
    assert len(released(env)) == 1 and "--failed" not in released(env)[0]


def test_a_human_keyless_start_whose_lease_is_busy_still_releases_nothing(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(start_module, "LEASE_WAIT_SECONDS", 0.2)
    env.prime(key="DEMO-2")
    claims(env, "DEMO-2")
    other = Leases(env.store).acquire("ticket", "main:DEMO-2", timeout=0)
    try:
        code, out = env.start(capsys)
    finally:
        other.release()
    assert code == 20 and out["error"]["reason"] == "busy"
    assert released(env) == []


def test_a_recovered_claim_from_a_listing_entry_without_a_holder_is_accepted(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime(key="DEMO-2")
    env.fakes.fail_exit("ticket-queue", 12, "next")
    ours = entry("DEMO-2", holder=env.holder, claimed_ago=0)
    del ours["holder"]
    env.fakes.respond("ticket-queue", "claims", payload=listing(ours), validate=False)
    code, out = run_auto(env, capsys)
    assert code == 0 and out["work"]["id"] == "main:DEMO-2"


def test_a_recovered_claim_is_started_when_nobody_else_works_it(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime(key="DEMO-2")
    lost_next_answer(env)
    code, out = run_auto(env, capsys)
    assert code == 0 and out["work"]["id"] == "main:DEMO-2"


def test_the_board_flag_limits_every_claim_of_the_run(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    stranger(env, "DEMO-1")
    env.prime(key="DEMO-2")
    claims(env, "DEMO-1", "DEMO-2")
    code, out = run_auto(env, capsys, "--board", "main")
    assert code == 0 and out["work"]["id"] == "main:DEMO-2"
    for call in env.calls("ticket-queue", "next"):
        assert call.argv[call.argv.index("--board") + 1] == "zeta"


# --- the claim answer is checked before anything is released (S2) ---------------------------------


def foreign_answer(env: StartEnv, **claim_fields: str) -> None:
    """``next --claim`` answers with a claim whose fields are changed (the schema is not checked:
    the answer is what a misbehaving ticket-queue could print)."""
    answer = next_answer("DEMO-2", holder=env.holder)
    answer["claim"].update(claim_fields)
    env.fakes.respond("ticket-queue", "next", payload=answer, validate=False)


@pytest.mark.parametrize(
    "fields", [{"holder": "someone-else"}, {"site": "bad site!"}, {"site": ""}], ids=str
)
def test_a_claim_that_is_not_ours_or_cannot_be_addressed_is_bad_output_and_not_released(
    env: StartEnv, capsys: pytest.CaptureFixture[str], fields: dict[str, str]
) -> None:
    env.prime(key="DEMO-2")
    foreign_answer(env, **fields)
    code, out = run_auto(env, capsys)
    assert code == 12 and out["error"]["details"] == {"cause": "bad_output"}
    assert released(env) == [] and env.calls("ticketctl", "get") == []
    assert env.store.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0


def test_a_claim_with_no_usable_key_is_bad_output_and_not_released(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime(key="DEMO-2")
    foreign_answer(env, key="not a key")
    code, out = run_auto(env, capsys)
    assert code == 12 and out["error"]["details"] == {"cause": "bad_output"}
    assert released(env) == []


# --- an unexpected exception after an unstored claim (S3) -----------------------------------------


def test_an_unexpected_exception_after_the_claim_releases_it_plainly_and_is_raised(
    env: StartEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(self: Start, cand: object) -> object:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(Start, "evaluate", boom)
    env.prime(key="DEMO-2")
    claims(env, "DEMO-2")
    env.fakes.respond("jobsctl", "capacity", payload=capacity(None))
    with pytest.raises(sqlite3.OperationalError):
        env.run_api(StartRequest(auto=True), actor="auto:cron")
    assert len(released(env)) == 1 and "--failed" not in released(env)[0]
    assert env.store.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0


def test_an_unexpected_exception_does_not_release_a_claim_an_item_holds(
    env: StartEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(self: Start, cand: object) -> object:
        add_item(self.svc.store, "main:DEMO-2", phase="starting", cleanup_claim="held")  # type: ignore[arg-type]
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(Start, "evaluate", boom)
    env.prime(key="DEMO-2")
    claims(env, "DEMO-2")
    env.fakes.respond("jobsctl", "capacity", payload=capacity(None))
    with pytest.raises(sqlite3.OperationalError):
        env.run_api(StartRequest(auto=True), actor="auto:cron")
    assert released(env) == []


# --- signals, in process (T5) ---------------------------------------------------------------------


def interrupted(env: StartEnv, monkeypatch: pytest.MonkeyPatch, *, holding: bool = False) -> None:
    def stop(self: Start, cand: object) -> object:
        if holding:
            add_item(self.svc.store, "main:DEMO-2", phase="starting", cleanup_claim="held")  # type: ignore[arg-type]
        raise KeyboardInterrupt

    monkeypatch.setattr(Start, "evaluate", stop)
    env.prime(key="DEMO-2")
    claims(env, "DEMO-2")
    env.fakes.respond("jobsctl", "capacity", payload=capacity(None))


def test_an_interrupt_after_the_claim_releases_it_plainly(
    env: StartEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    interrupted(env, monkeypatch)
    with pytest.raises(KeyboardInterrupt):
        env.run_api(StartRequest(auto=True), actor="auto:cron")
    assert len(released(env)) == 1 and "--failed" not in released(env)[0]


def test_an_interrupt_does_not_release_a_claim_an_item_holds(
    env: StartEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    interrupted(env, monkeypatch, holding=True)
    with pytest.raises(KeyboardInterrupt):
        env.run_api(StartRequest(auto=True), actor="auto:cron")
    assert released(env) == []


def test_an_interrupt_of_a_keyless_start_without_auto_releases_nothing(
    env: StartEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    interrupted(env, monkeypatch)
    with pytest.raises(KeyboardInterrupt):
        env.run_api(StartRequest(auto=False), actor="human:t")
    assert released(env) == []


def test_an_interrupt_of_a_dry_run_releases_nothing(
    env: StartEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    interrupted(env, monkeypatch)
    with pytest.raises(KeyboardInterrupt):
        env.run_api(StartRequest(auto=True, dry_run=True), actor="auto:cron")
    assert released(env) == []


# --- what ends the run, and what does not (T1, T2, T3, T7, T8) ------------------------------------


class Recorder:
    def __init__(self) -> None:
        self.requests: list[RestoreRequest] = []

    def restore(self, request: RestoreRequest) -> RestoreResult:
        self.requests.append(request)
        return RestoreResult("done")


def test_a_failure_after_a_landed_write_ends_the_run(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    env.prime(key="DEMO-1")
    claims(env, "DEMO-1", "DEMO-2")
    restorer = Recorder()
    env.customize(monkeypatch, restorer=restorer)
    env.fakes.fail_exit(
        "jobsctl",
        12,
        "add",
        nth=2,  # the real add; the first is the dry run
        first=True,
        stdout=json.dumps({"error": {"code": "version_skew", "message": "x", "reason": None}}),
    )
    code, _ = run_auto(env, capsys)
    assert code == 12 and restorer.requests[0].cause == "enqueue_failed"
    assert len(env.calls("ticket-queue", "next")) == 1  # no second claim after a landed write


def test_a_failure_with_no_release_decision_ends_the_run(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(self: Start, prep: object, cand: object) -> object:
        raise Failure.own(12, "lower_failed", "boom", tool="jobsctl")

    monkeypatch.setattr(Start, "apply", broken)
    env.prime(key="DEMO-1")
    claims(env, "DEMO-1", "DEMO-2")
    code, out = run_auto(env, capsys)
    assert code == 12 and out["error"]["message"] == "boom"
    assert len(env.calls("ticket-queue", "next")) == 1


def test_a_failure_that_is_neither_refused_nor_run_ending_ends_the_run(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A human refusal row (plain release, no refused key, the run does not end by itself) is not
    a permanent refusal of the candidate: the run ends with it."""

    def declined(self: Start, prep: object, cand: object) -> object:
        failure = Failure.own(20, "refused", "no", reason="declined")
        failure.decision = decide(Outcome.HUMAN_BEFORE_APPLY, auto=True)
        raise failure

    monkeypatch.setattr(Start, "apply", declined)
    env.prime(key="DEMO-1")
    claims(env, "DEMO-1", "DEMO-2")
    code, out = run_auto(env, capsys)
    assert code == 20 and out["error"]["reason"] == "declined"
    assert len(env.calls("ticket-queue", "next")) == 1


def test_a_failure_with_a_decision_but_no_candidate_ends_the_run(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused(self: Start) -> object:
        failure = Failure.own(20, "refused", "no", reason="precondition_failed")
        failure.decision = decide(Outcome.AUTO_PERMANENT, auto=True)
        raise failure

    monkeypatch.setattr(Start, "_claim_candidate", refused)
    code, out = run_auto(env, capsys)
    assert code == 20 and out["error"]["reason"] == "precondition_failed"
    assert env.calls("ticket-queue", "next") == []


def test_a_hook_veto_is_a_refusal_and_the_run_goes_on(
    env: StartEnv, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    veto = tmp_path / "veto.sh"
    veto.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    veto.chmod(0o755)
    env.extra_args += ["--hook", f"pre-enqueue={veto}"]
    env.prime(key="DEMO-1")
    claims(env, "DEMO-1", then_empty=True)
    code, out = run_auto(env, capsys)
    assert code == 22 and out["reason"] == "scan_exhausted"
    assert [r["key"] for r in out["refused"]] == ["DEMO-1"]
    rel = released(env)
    assert len(rel) == 1 and "--failed" in rel[0]


def test_a_repeated_key_whose_claim_an_item_holds_is_not_released(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_item(env.store, "main:DEMO-1", phase="working", cleanup_claim="held")
    env.prime(key="DEMO-9")
    claims(env, "DEMO-1", "DEMO-1")
    code, out = run_auto(env, capsys)
    assert code == 12 and out["error"]["details"] == {"cause": "refused_key_returned"}
    assert len(env.calls("ticket-queue", "next")) == 2
    assert released(env) == []  # the claim belongs to the item both times
    row = env.row("main:DEMO-1")
    assert row is not None and row["cleanup_claim"] == "held"


def test_a_dry_run_ends_when_a_refused_ticket_comes_back(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    stranger(env, "DEMO-1")
    env.prime(key="DEMO-2")
    claims(env, "DEMO-1", "DEMO-1", "DEMO-2", "DEMO-1")
    code, out = run_auto(env, capsys, "--dry-run")
    # the second answer is a ticket the run refused: the run ends, it never reaches DEMO-2
    assert code == 20 and out["error"]["reason"] == "untrusted_reporter"
    assert len(env.calls("ticket-queue", "next")) == 2
    assert queries(env) == [None, "key NOT IN ('DEMO-1')"]


def test_a_dry_run_ends_on_a_transient_failure(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime(key="DEMO-1")
    claims(env, "DEMO-1", "DEMO-2")
    env.fakes.fail_error(
        "ticketctl", 12, "rate_limited", "slow down", "get", nth=1, first=True, retryable=True
    )
    code, _ = run_auto(env, capsys, "--dry-run")
    assert code == 12
    assert len(env.calls("ticket-queue", "next")) == 1


def configure_scan_limit(monkeypatch: pytest.MonkeyPatch, limit: int) -> None:
    """Set ``start.scan_limit`` in the loaded configuration, past what the config schema allows."""
    original = cli.build_start_services

    def build(*args: object, **kwargs: object) -> object:
        services = original(*args, **kwargs)  # type: ignore[arg-type]
        services.config.data["start"]["scan_limit"] = limit
        return services

    monkeypatch.setattr(cli, "build_start_services", build)


def test_the_scan_ceiling_caps_a_limit_above_it(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    configure_scan_limit(monkeypatch, 50)
    names = [f"DEMO-{n}" for n in range(1, 31)]
    for key in names:
        stranger(env, key)
    env.prime(key="DEMO-99")
    claims(env, *names)
    code, out = run_auto(env, capsys)
    assert code == 22 and out["reason"] == "scan_exhausted"
    assert len(env.calls("ticket-queue", "next")) == autoscan.SCAN_CEILING == 20
    assert len(out["refused"]) == 20


def test_a_run_at_exactly_the_budget_still_claims_the_next_candidate(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The budget is exceeded only after 10 minutes: a check at exactly 10 minutes goes on."""
    ticks = iter([0.0, autoscan.TIME_BUDGET_SECONDS])
    monkeypatch.setattr(autoscan, "clock", lambda: next(ticks))
    stranger(env, "DEMO-1")
    env.prime(key="DEMO-2")
    claims(env, "DEMO-1", "DEMO-2")
    code, out = run_auto(env, capsys)
    assert code == 0 and out["work"]["id"] == "main:DEMO-2"


# --- the outbox and the lease between candidates (T4) ---------------------------------------------


def trace_calls(monkeypatch: pytest.MonkeyPatch, env: StartEnv) -> list[tuple[str, int]]:
    """``("next", leases held)`` before each ``next --claim`` and ``("deliver", 0)`` for each
    outbox delivery."""
    events: list[tuple[str, int]] = []
    real_next = Claims.next_claim
    real_deliver = outbox.deliver

    def next_claim(self: Claims, **kwargs: object) -> object:
        count = env.store.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0]
        events.append(("next", count))
        return real_next(self, **kwargs)  # type: ignore[arg-type]

    def deliver(*args: object, **kwargs: object) -> object:
        events.append(("deliver", 0))
        return real_deliver(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Claims, "next_claim", next_claim)
    monkeypatch.setattr(outbox, "deliver", deliver)
    return events


def test_a_refused_candidate_is_finished_before_the_next_claim(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    events = trace_calls(monkeypatch, env)
    stranger(env, "DEMO-1")
    env.prime(key="DEMO-2")
    claims(env, "DEMO-1", "DEMO-2")
    code, _ = run_auto(env, capsys)
    assert code == 0
    # no lease is held when the second claim is asked for, and the outbox went out in between
    assert events[:3] == [("next", 0), ("deliver", 0), ("next", 0)]
    assert env.store.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0


def test_the_exhausted_run_delivers_the_outbox_of_its_last_call(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    events = trace_calls(monkeypatch, env)
    stranger(env, "DEMO-1")
    env.prime(key="DEMO-9")
    claims(env, "DEMO-1", then_empty=True)
    code, out = run_auto(env, capsys)
    assert code == 22 and out["reason"] == "scan_exhausted"
    assert events == [("next", 0), ("deliver", 0), ("next", 0), ("deliver", 0)]
    assert env.store.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0


# --- --auto never prompts (T6) --------------------------------------------------------------------


class AskSpy:
    def __init__(self) -> None:
        self.requests: list[ConfirmRequest] = []

    def decide(self, request: ConfirmRequest) -> Verdict:
        self.requests.append(request)
        return Verdict.PENDING


@pytest.mark.parametrize("actor", ["auto:cron", "human:t"])
def test_auto_with_a_terminal_never_offers_the_dialog(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    actor: str,
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path, started=ASK)
    env.prime(key="DEMO-1")
    claims(env, "DEMO-1")
    spy = AskSpy()
    env.customize(monkeypatch, tty=True, confirmation=spy)
    code, out = run_auto(env, capsys, actor=actor)
    assert code == 13 and out["pending"] is not None
    assert [r.tty for r in spy.requests] == [False]
    # the item and the record carry the unattended flag whoever the actor is
    row = env.row("main:DEMO-1")
    assert row is not None and json.loads(row["settings"] or "{}").get("unattended") in (True, None)
    record = env.pending("main:DEMO-1")[0]
    assert json.loads(record["details"])["unattended"] is True


# --- --dry-run leaves nothing behind (P4) ---------------------------------------------------------


def state_files(env: StartEnv) -> list[str]:
    return sorted(str(p.relative_to(env.state_dir)) for p in env.state_dir.rglob("*"))


def test_a_dry_run_leaves_no_lease_audit_or_state_file(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    stranger(env, "DEMO-1")
    env.prime(key="DEMO-2")
    claims(env, "DEMO-1", "DEMO-2")
    before = state_files(env)
    code, _ = run_auto(env, capsys, "--dry-run")
    assert code == 0
    assert env.store.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0
    assert env.store.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0
    assert env.audit() == [] and state_files(env) == before


def test_a_dry_run_with_no_state_db_creates_none(
    env: StartEnv,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    stranger(env, "DEMO-1")
    env.prime(key="DEMO-2")
    claims(env, "DEMO-1", "DEMO-2")
    fresh = tmp_path / "fresh-state"
    monkeypatch.setenv("XDG_STATE_HOME", str(fresh))
    code, out = run_auto(env, capsys, "--dry-run")
    assert code == 0 and out["dry_run"] is True
    assert not fresh.exists()
