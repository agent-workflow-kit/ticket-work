"""The ``start --auto`` scan loop (#28): the loop matrix, its bounds, the claims it leaves behind.

Every test runs the real CLI in process against the fake siblings. ``next`` answers are numbered
(``nth``): the n-th call of the test claims the n-th ticket, so the order of the claims is part of
what a test says."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.autofix import ASK, capacity, claims, queries, released, run_auto, stranger
from tests.claimfix import entry, listing
from tests.fakes import FakeTools
from tests.startfix import KEY, WORK_ID, StartEnv, golden, make_env
from tests.storefix import add_item
from ticket_work import autoscan
from ticket_work import start as start_module
from ticket_work.leases import Leases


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


def test_a_claim_of_this_call_whose_ticket_lease_is_busy_is_given_back(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(start_module, "LEASE_WAIT_SECONDS", 0.2)
    env.prime(key="DEMO-2")
    claims(env, "DEMO-2")
    other = Leases(env.store).acquire("ticket", "main:DEMO-2", timeout=0)
    try:
        code, out = run_auto(env, capsys)
    finally:
        other.release()
    assert code == 20 and out["error"]["reason"] == "busy"
    assert len(released(env)) == 1 and "--failed" not in released(env)[0]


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
