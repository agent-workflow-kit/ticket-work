"""Crash windows of the claim operations: ticket-queue and the local store are two writes, so a
process killed between them (or before the first, or after the last) must leave a state that the
next step repairs or retries safely: a claim never leaks and is never double-held.

The child process runs the code under test with the fakes' crash fault armed; the parent then runs
the next sync step against the store the child left behind."""

from __future__ import annotations

import signal
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.claimfix import (
    INSTANCE,
    NOW,
    SITE,
    Env,
    claim_answer,
    entry,
    listing,
    make_env,
    ts,
)
from tests.fakes import FakeTools
from tests.helpers import isolated_env
from ticket_work.claims import run_step

PRELUDE = """
import sys
from datetime import datetime
from ticket_work import durations
from ticket_work.claims import Claims, run_step, mark_released, store_claim
from ticket_work.gateway import Gateway
from ticket_work.leases import Leases
from ticket_work.statedir import state_dir_path
from ticket_work.store import Store
durations.now = lambda: datetime.fromisoformat({now!r})
store = Store.open({instance!r})
claims = Claims(Gateway(), state_dir_path(), store.holder, actor="auto:test")
leases = Leases(store)
"""


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> Env:
    return make_env(monkeypatch, fakes, tmp_path)


def run_child(env: Env, tmp_path: Path, body: str) -> tuple[int, str]:
    script = PRELUDE.format(now=NOW.isoformat(), instance=INSTANCE) + body + "\nprint('finished')\n"
    child_env = {
        **isolated_env(tmp_path),
        "PATH": str(env.fakes.bin),
        "TICKET_WORK_INSTANCE": INSTANCE,
        **env.fakes.child_env(),
    }
    child = subprocess.Popen(
        [sys.executable, "-c", script],
        env=child_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    out, err = child.communicate(timeout=90)
    assert "Traceback" not in err, err
    return child.returncode, out


def killed(code: int, out: str) -> None:
    assert code == -signal.SIGKILL and "finished" not in out


def listed(env: Env, *entries: dict[str, Any], nth: int, **kw: Any) -> None:
    env.fakes.respond("ticket-queue", "claims", payload=listing(*entries, **kw), nth=nth)


# --- a first claim (the start order) -------------------------------------------------------------


def test_crash_after_the_claim_before_anything_is_stored_does_not_leak(
    env: Env, tmp_path: Path
) -> None:
    """ticket-queue holds the claim, the store has no item: the sweep releases it after the grace;
    before the grace it leaves it alone (the start may still be running)."""
    env.fakes.crash("after", "ticket-queue", "claim", nth=1)
    killed(*run_child(env, tmp_path, f"claims.claim({SITE!r}, 'AB-1')"))
    assert [r["result"] for r in env.audit()] == ["attempted"]  # no outcome: reads as unknown
    listed(env, entry("AB-1", holder=env.holder, renewed_ago=60), nth=1)
    old = entry("AB-1", holder=env.holder, renewed_ago=60 + 16 * 60)
    listed(env, old, nth=2)  # the listing, then the read again under the lease
    listed(env, old, nth=3)
    run_step(env.store, env.leases, env.claims)
    assert env.calls("release") == []
    env.clock.advance(16 * 60)
    report = run_step(env.store, env.leases, env.claims)
    assert report.released == 1 and len(env.calls("release")) == 1


def test_crash_before_the_claim_sends_nothing_and_a_retry_claims_once(
    env: Env, tmp_path: Path
) -> None:
    env.fakes.crash("before", "ticket-queue", "claim", nth=1)
    killed(*run_child(env, tmp_path, f"claims.claim({SITE!r}, 'AB-1')"))
    env.fakes.respond("ticket-queue", "claim", payload=claim_answer(holder=env.holder))
    assert env.claims.claim(SITE, "AB-1").held
    assert env.calls("release") == []


def test_crash_after_the_claim_and_after_the_item_is_stored_is_a_normal_held_item(
    env: Env, tmp_path: Path
) -> None:
    """The transaction that stores the item sets ``cleanup.claim: held`` with it: a crash after
    it leaves nothing for the sweep and nothing to repair."""
    wid = env.item(phase="starting", cleanup_claim="released")
    claim = claim_answer(holder=env.holder)["claim"]
    body = (
        f"lease = leases.acquire('ticket', {wid!r}, timeout=1)\n"
        f"with store.transaction(lease) as conn:\n"
        f"    store_claim(conn, {wid!r}, {claim!r})\n"
        "import os, signal\nos.kill(os.getpid(), signal.SIGKILL)\n"
    )
    killed(*run_child(env, tmp_path, body))
    listed(env, entry("AB-1", holder=env.holder, renewed_ago=7200, remaining=10_000), nth=1)
    run_step(env.store, env.leases, env.claims)
    assert env.row(wid)["cleanup_claim"] == "held" and env.calls("release") == []


# --- renewal and re-take -----------------------------------------------------------------------


def test_crash_after_a_renewal_before_the_store_write_is_repaired_from_the_listing(
    env: Env, tmp_path: Path
) -> None:
    wid = env.item()
    listed(env, entry(holder=env.holder, remaining=100), nth=1)
    env.fakes.crash("after", "ticket-queue", "claim", nth=1)
    killed(*run_child(env, tmp_path, "run_step(store, leases, claims)"))
    assert env.row(wid)["claim"] is None  # the store never saw the renewal
    listed(env, entry(holder=env.holder, remaining=14_000), nth=1)
    run_step(env.store, env.leases, env.claims)
    assert len(env.calls("claim")) == 1  # not renewed twice
    assert env.row(wid)["claim"] is not None and env.row(wid)["cleanup_claim"] == "held"


def test_crash_before_a_renewal_is_retried_by_the_next_step(env: Env, tmp_path: Path) -> None:
    wid = env.item()
    listed(env, entry(holder=env.holder, remaining=100), nth=1)
    listed(env, entry(holder=env.holder, remaining=100), nth=2)
    env.fakes.crash("before", "ticket-queue", "claim", nth=1)
    killed(*run_child(env, tmp_path, "run_step(store, leases, claims)"))
    env.fakes.respond(
        "ticket-queue", "claim", payload=claim_answer(holder=env.holder, renewed=True)
    )
    assert run_step(env.store, env.leases, env.claims).renewed == [wid]


def test_crash_after_a_retake_before_the_store_write_clears_claim_lost_next_time(
    env: Env, tmp_path: Path
) -> None:
    wid = env.item()
    env.fakes.fail_error("ticket-queue", 20, "refused", reason="claimed", command="claim", nth=1)
    listed(env, nth=1)  # lapsed
    run_step(env.store, env.leases, env.claims)
    assert env.attention(wid) == ["claim_lost"]
    # the other holder let go; the re-take lands and the process dies before it stores anything
    env.fakes.crash("after", "ticket-queue", "claim", nth=1)
    listed(env, nth=1)
    killed(*run_child(env, tmp_path, "run_step(store, leases, claims)"))
    assert env.attention(wid) == ["claim_lost"]
    listed(env, entry(holder=env.holder, remaining=14_000), nth=1)
    run_step(env.store, env.leases, env.claims)
    assert env.attention(wid) == [] and len(env.calls("claim")) == 2  # no third claim call


def test_a_lost_claim_is_never_double_held_by_two_retakes(env: Env) -> None:
    """Two steps in a row on a lapsed claim: the second sees the first one's claim in the listing
    and does not claim again."""
    wid = env.item()
    env.fakes.respond("ticket-queue", "claim", payload=claim_answer(holder=env.holder))
    listed(env, nth=1)
    run_step(env.store, env.leases, env.claims)
    listed(env, entry(holder=env.holder, remaining=14_000), nth=1)
    run_step(env.store, env.leases, env.claims)
    assert len(env.calls("claim")) == 1 and env.row(wid)["cleanup_claim"] == "held"


# --- release ---------------------------------------------------------------------------------


@pytest.mark.parametrize("when", ["before", "after"])
def test_crash_around_the_release_of_a_finished_item_converges(
    env: Env, tmp_path: Path, when: str
) -> None:
    wid = env.item(phase="failed", updated=ts(NOW - timedelta(hours=1)))
    listed(env, entry(holder=env.holder), nth=1)
    env.fakes.crash(when, "ticket-queue", "release", nth=1)
    killed(*run_child(env, tmp_path, "run_step(store, leases, claims)"))
    assert env.row(wid)["cleanup_claim"] == "held"  # the store write never happened
    # after: the claim is gone from ticket-queue; before: it is still listed
    listed(env, *([] if when == "after" else [entry(holder=env.holder)]), nth=1)
    env.fakes.respond("ticket-queue", "release", sample="release/unchanged", nth=1)
    run_step(env.store, env.leases, env.claims)
    assert env.row(wid)["cleanup_claim"] == "released"
    assert len(env.calls("release")) == 2


def test_crash_after_a_sweep_release_needs_no_repair(env: Env, tmp_path: Path) -> None:
    old = entry("ZZ-9", holder=env.holder, renewed_ago=3600)
    listed(env, old, nth=1)  # the listing, then the read again under the lease
    listed(env, old, nth=2)
    env.fakes.crash("after", "ticket-queue", "release", nth=1)
    killed(*run_child(env, tmp_path, "run_step(store, leases, claims)"))
    listed(env, nth=1)
    report = run_step(env.store, env.leases, env.claims)
    assert report.released == 0 and report.errors == [] and len(env.calls("release")) == 1


def test_crash_after_the_divergence_release_stays_diverged_and_never_ends_in_claim_lost(
    env: Env, tmp_path: Path
) -> None:
    """``ticket_diverged`` is recorded before the release, so a crash after the release that
    landed (the store still says held) leaves a diverged item, not a lapsed claim: the next step
    finishes the release (ticket-queue counts it released) and takes no claim."""
    wid = env.item()
    listed(env, entry(holder=env.holder, remaining=100), nth=1)
    env.fakes.fail_error(
        "ticket-queue", 20, "refused", reason="gone", command="claim", argv_has=("--renew",)
    )
    env.fakes.crash("after", "ticket-queue", "release", nth=1)
    killed(*run_child(env, tmp_path, "run_step(store, leases, claims)"))
    assert env.row(wid)["cleanup_claim"] == "held" and env.attention(wid) == ["ticket_diverged"]
    listed(env, nth=1)  # the claim is gone from ticket-queue
    env.fakes.respond("ticket-queue", "release", sample="release/unchanged", nth=2)
    env.fakes.fail_error("ticket-queue", 20, "refused", reason="gone", command="claim")
    report = run_step(env.store, env.leases, env.claims)
    assert env.attention(wid) == ["ticket_diverged"]  # never claim_lost
    assert env.row(wid)["cleanup_claim"] == "released" and report.diverged == [wid]
    assert len(env.calls("claim")) == 1  # only the refused renewal of the first run
    run_step(env.store, env.leases, env.claims)
    assert len(env.calls("release")) == 2  # released once more at most, then excluded


def test_crash_before_the_divergence_release_is_finished_by_the_next_step(
    env: Env, tmp_path: Path
) -> None:
    wid = env.item()
    listed(env, entry(holder=env.holder, remaining=100), nth=1)
    env.fakes.fail_error(
        "ticket-queue", 20, "refused", reason="gone", command="claim", argv_has=("--renew",)
    )
    env.fakes.crash("before", "ticket-queue", "release", nth=1)
    killed(*run_child(env, tmp_path, "run_step(store, leases, claims)"))
    assert env.row(wid)["cleanup_claim"] == "held" and env.attention(wid) == ["ticket_diverged"]
    listed(env, entry(holder=env.holder, remaining=100), nth=1)
    env.fakes.respond("ticket-queue", "release", sample="release/unchanged", nth=1)
    run_step(env.store, env.leases, env.claims)
    assert env.row(wid)["cleanup_claim"] == "released" and env.attention(wid) == ["ticket_diverged"]


def test_crash_after_the_attention_before_the_release_is_a_diverged_item(
    env: Env, tmp_path: Path
) -> None:
    """The window between the two writes: killed after the attention transaction."""
    wid = env.item()
    listed(env, entry(holder=env.holder, remaining=100), nth=1)
    env.fakes.fail_error(
        "ticket-queue", 20, "refused", reason="hidden", command="claim", argv_has=("--renew",)
    )
    env.fakes.crash("before", "ticket-queue", "release", nth=1)
    killed(*run_child(env, tmp_path, "run_step(store, leases, claims)"))
    listed(env, nth=1)  # the claim lapsed meanwhile
    env.fakes.respond("ticket-queue", "release", sample="release/unchanged", nth=1)
    run_step(env.store, env.leases, env.claims)
    assert env.attention(wid) == ["ticket_diverged"]  # not claim_lost: no re-take was tried
    assert env.calls("claim")[-1].argv.count("--renew") == 1 and len(env.calls("claim")) == 1


def test_a_claim_that_is_not_ours_is_never_released_by_the_lost_path(env: Env) -> None:
    wid = env.item()
    listed(env, nth=1)
    env.fakes.fail_error("ticket-queue", 20, "refused", reason="claimed", command="claim")
    run_step(env.store, env.leases, env.claims)
    assert env.attention(wid) == ["claim_lost"] and env.calls("release") == []
