"""Claim operations and the claims sync step (docs/interface.md, Claim release rules, Sync order
step Claims, Stale and diverged work)."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.claimfix import (
    NOW,
    SITE,
    Env,
    claim_answer,
    entry,
    hidden,
    listing,
    make_env,
    next_answer,
    ts,
)
from tests.fakes import FakeTools
from tests.storefix import add_item
from ticket_work import claims as cl
from ticket_work.claims import (
    ClaimError,
    Decision,
    Outcome,
    ReleaseMode,
    decide,
    needs_renewal,
    refused_query,
    run_step,
)
from ticket_work.gateway import LowerFailure
from ticket_work.statedir import StateError


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> Env:
    return make_env(monkeypatch, fakes, tmp_path)


# --- the release table: one test per row ------------------------------------------------------

P, F, N = ReleaseMode.PLAIN, ReleaseMode.FAILED, ReleaseMode.NONE


@pytest.mark.parametrize(
    ("outcome", "kwargs", "expected"),
    [
        # row 1: a human refusal, decline, veto, rejected or expired pending start, diverged
        # ticket, restart refusal: plain release
        (Outcome.HUMAN_BEFORE_APPLY, {}, Decision(P, False, False)),
        # row 2: --auto permanent refusal: release --failed, key on the refused list
        (Outcome.AUTO_PERMANENT, {"auto": True}, Decision(F, True, False)),
        # row 3: --auto already_started: plain, key on the refused list
        (Outcome.AUTO_ALREADY_STARTED, {"auto": True}, Decision(P, True, False)),
        # row 4: transient before step 10: plain; an --auto run ends
        (Outcome.TRANSIENT_BEFORE_APPLY, {}, Decision(P, False, False)),
        (Outcome.TRANSIENT_BEFORE_APPLY, {"auto": True}, Decision(P, False, True)),
        # row 5: a failure after a write landed: --failed ...
        (Outcome.FAILURE_AFTER_WRITE, {}, Decision(F, False, False)),
        # ... except plain for a transient or retryable error, a canceled job, our own crash
        (Outcome.FAILURE_AFTER_WRITE, {"transient": True}, Decision(P, False, False)),
        (Outcome.FAILURE_AFTER_WRITE, {"retryable": True}, Decision(P, False, False)),
        (Outcome.FAILURE_AFTER_WRITE, {"human_canceled": True}, Decision(P, False, False)),
        (Outcome.FAILURE_AFTER_WRITE, {"own_crash": True}, Decision(P, False, False)),
        # row 6: a keyless refusal for a finished item: plain (the claim is this call's)
        (Outcome.FOUND_FINISHED_ITEM, {}, Decision(P, False, False)),
        (Outcome.FOUND_FINISHED_ITEM, {"auto": True}, Decision(P, True, False)),
        # row 7: a keyless refusal for an active item: nothing is released
        (Outcome.FOUND_ACTIVE_ITEM, {}, Decision(N, False, False)),
        (Outcome.FOUND_ACTIVE_ITEM, {"auto": True}, Decision(N, True, False)),
        # row 8: sync Cleanup after the teardown (or none needed): plain
        (Outcome.CLEANUP_DONE, {}, Decision(P, False, False)),
    ],
)
def test_release_table_row(outcome: Outcome, kwargs: dict[str, bool], expected: Decision) -> None:
    assert decide(outcome, **kwargs) == expected


def test_release_table_has_one_row_per_outcome() -> None:
    assert set(cl.RELEASE_TABLE) == set(Outcome)


def test_only_a_failure_after_a_write_has_exceptions() -> None:
    for outcome in set(Outcome) - {Outcome.FAILURE_AFTER_WRITE}:
        plain = decide(outcome, auto=True)
        assert decide(outcome, auto=True, transient=True, own_crash=True) == plain


# --- the refused-key query --------------------------------------------------------------------


def test_refused_query_lists_distinct_keys_in_order() -> None:
    assert refused_query(["AB-1", "CD_2-30", "AB-1"]) == "key NOT IN ('AB-1', 'CD_2-30')"


def test_refused_query_is_none_without_keys() -> None:
    assert refused_query([]) is None


@pytest.mark.parametrize(
    "bad",
    ["main:AB-1", "ab-1) OR (1=1", "AB-1'; DROP", "AB-1 ", "", "AB-", "-1", "AB-1\n", "é-1"],
)
def test_refused_query_rejects_anything_but_a_bare_key(bad: str) -> None:
    with pytest.raises(ClaimError):
        refused_query(["AB-1", bad])


def test_refused_query_caps_at_nineteen_keys() -> None:
    assert refused_query(f"A-{n}" for n in range(19)) is not None
    with pytest.raises(ClaimError):
        refused_query(f"A-{n}" for n in range(20))


# --- the TTL math -----------------------------------------------------------------------------


def _entry(**kw: Any) -> cl.Entry:
    parsed = cl.parse_entry(entry(holder="h", **kw))
    assert parsed is not None
    return parsed


@pytest.mark.parametrize(
    ("remaining", "ttl", "below", "due"),
    [
        (7199, 14400, 0.5, True),  # just under half
        (7200, 14400, 0.5, False),  # exactly half: not below
        (7201, 14400, 0.5, False),
        (0, 14400, 0.5, True),
        (-5, 14400, 0.5, True),  # already expired but still listed
        (14399, 14400, 1.0, True),  # renew_below 1 renews always
        (14400, 14400, 1.0, False),
        (200, 14400, 0.01, False),
        (143, 14400, 0.01, True),
    ],
)
def test_needs_renewal_at_the_clock(remaining: int, ttl: int, below: float, due: bool) -> None:
    assert needs_renewal(_entry(remaining=remaining, ttl=ttl), below, NOW) is due


def test_needs_renewal_follows_the_clock_not_expires_in_s() -> None:
    e = _entry(remaining=10_000, ttl=14_400)
    assert needs_renewal(e, 0.5, NOW) is False
    assert needs_renewal(e, 0.5, NOW + timedelta(seconds=3000)) is True


def test_a_claim_whose_life_is_unknown_is_renewed() -> None:
    parsed = cl.parse_entry(hidden())
    assert parsed is not None and parsed.hidden
    assert needs_renewal(parsed, 0.5, NOW) is True


# --- untrusted lower output -------------------------------------------------------------------


def test_parse_entry_drops_malformed_entries() -> None:
    good = entry(holder="h")
    for broken in (
        None,
        "x",
        [],
        {**good, "key": "AB-1; rm -rf"},
        {**good, "key": 5},
        {**good, "site": "a b"},
        {**good, "site": "../x"},
    ):
        assert cl.parse_entry(broken) is None


def test_parse_entry_ignores_garbage_fields() -> None:
    parsed = cl.parse_entry(
        {**entry(holder="h"), "expires_at": "tomorrow", "ttl_s": -4, "ticket_state": "evil"}
    )
    assert parsed is not None
    assert (parsed.expires_at, parsed.ttl_s, parsed.state) == (None, None, None)


def test_a_listing_with_a_dropped_entry_is_not_complete() -> None:
    parsed = cl.parse_listing(listing(entry(holder="h"), {"key": "bad"}))
    assert (len(parsed.entries), parsed.complete) == (1, False)


def test_a_listing_that_says_incomplete_is_incomplete() -> None:
    assert cl.parse_listing(listing(complete=False)).complete is False
    assert cl.parse_listing("nonsense").complete is False
    assert cl.parse_listing({"claims": "x"}).complete is False


def test_stored_claim_needs_the_three_fields() -> None:
    good = claim_answer(holder="h")["claim"]
    assert cl.stored_claim(good) == {
        "expires_at": good["expires_at"],
        "renewed_at": good["renewed_at"],
        "state": "ok",
    }
    assert cl.stored_claim({**good, "expires_at": "soon"}) is None
    assert cl.stored_claim({**good, "ticket_state": "weird"}) is None
    assert cl.stored_claim("x") is None


# --- claim, renew, re-take ---------------------------------------------------------------------


def test_claim_sends_the_holder_and_audits_the_pair(env: Env) -> None:
    env.fakes.respond("ticket-queue", "claim", payload=claim_answer(holder=env.holder))
    result = env.claims.claim(SITE, "AB-1")
    assert result.held and result.renewed is False
    (call,) = env.calls("claim")
    assert call.argv[:6] == ("claim", "AB-1", "--site", SITE, "--holder", env.holder)
    assert "--renew" not in call.argv and "--ttl" not in call.argv
    attempted, outcome = env.audit()
    assert (attempted["action"], attempted["target"], attempted["result"]) == (
        "claim",
        f"{SITE}:AB-1",
        "attempted",
    )
    assert (outcome["result"], outcome["changed"]) == ("ok", True)
    assert outcome["attempt_id"] == attempted["attempt_id"]


def test_claim_passes_the_configured_ttl(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path, ttl="2h")
    env.fakes.respond("ticket-queue", "claim", payload=claim_answer(holder=env.holder))
    env.claims.claim(SITE, "AB-1")
    argv = env.calls("claim")[0].argv
    assert argv[argv.index("--ttl") + 1] == "2h"


def test_a_bad_ttl_or_renew_below_is_refused(env: Env) -> None:
    with pytest.raises(ClaimError):
        cl.Claims(env.claims.gateway, env.state_dir, env.holder, actor="a", ttl="2 hours")
    for bad in (0, 1.5, -1):
        with pytest.raises(ClaimError):
            cl.Claims(env.claims.gateway, env.state_dir, env.holder, actor="a", renew_below=bad)


def test_renew_is_a_separate_audit_action(env: Env) -> None:
    env.fakes.respond(
        "ticket-queue", "claim", payload=claim_answer(holder=env.holder, renewed=True)
    )
    result = env.claims.claim(SITE, "AB-1", renew=True)
    assert result.held and result.renewed is True
    assert "--renew" in env.calls("claim")[0].argv
    assert env.audit()[0]["action"] == "claim_renew"


@pytest.mark.parametrize(
    ("site", "key"),
    [("main", "AB-1 --force"), ("main", "-x"), ("--site", "AB-1"), ("a/b", "AB-1"), ("", "AB-1")],
)
def test_claim_refuses_arguments_that_could_be_flags(env: Env, site: str, key: str) -> None:
    with pytest.raises(ClaimError):
        env.claims.claim(site, key)
    assert env.fakes.calls() == []


def test_a_failed_audit_begin_sends_nothing(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_a: Any, **_k: Any) -> None:
        raise StateError("lock_timeout", "no audit")

    monkeypatch.setattr(cl.Attempt, "begin", refuse)
    with pytest.raises(StateError):
        env.claims.claim(SITE, "AB-1")
    with pytest.raises(StateError):
        env.claims.release(SITE, "AB-1")
    with pytest.raises(StateError):
        env.claims.next_claim()
    assert env.fakes.calls() == []


def test_a_failed_audit_finish_is_only_a_warning(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_a: Any, **_k: Any) -> None:
        raise StateError("lock_timeout", "no audit")

    monkeypatch.setattr(cl.Attempt, "finish", refuse)
    env.fakes.respond("ticket-queue", "claim", payload=claim_answer(holder=env.holder))
    result = env.claims.claim(SITE, "AB-1")
    assert result.held and result.call.warnings == ("audit_finish_failed",)


def test_a_refused_claim_carries_the_lower_reason(env: Env) -> None:
    env.fakes.fail_error("ticket-queue", 20, "refused", reason="claimed", command="claim")
    result = env.claims.claim(SITE, "AB-1")
    assert (result.status, result.reason) == ("refused", "claimed")
    assert [r["result"] for r in env.audit()] == ["attempted", "failed"]
    assert env.audit()[1]["reason"] == "claimed"


def test_a_hostile_refusal_cannot_inject_a_reason(env: Env) -> None:
    env.fakes.fail_error(
        "ticket-queue",
        20,
        "refused",
        message="\x1b[31m<script> ‮ evil\n" * 50,
        reason="claimed",
        validate=False,
        command="claim",
        details={"x": "\x00" * 10},
    )
    result = env.claims.claim(SITE, "AB-1")
    assert result.status == "refused"
    assert result.call.outcome is not None
    assert "\x1b" not in str(result.call.outcome.envelope())
    assert "‮" not in str(result.call.outcome.envelope())


def test_a_refusal_without_a_usable_reason_is_still_a_refusal(env: Env) -> None:
    env.fakes.fail_error(
        "ticket-queue", 20, "refused", reason="Not A Reason!", validate=False, command="claim"
    )
    result = env.claims.claim(SITE, "AB-1")
    assert (result.status, result.reason) == ("refused", "refused")


# --- an unknown outcome is resolved through claims --holder -----------------------------------


def test_unknown_claim_outcome_with_the_claim_in_the_listing_is_held(env: Env) -> None:
    env.fakes.fail_exit("ticket-queue", 12, "claim", stderr="boom")
    env.fakes.respond("ticket-queue", "claims", payload=listing(entry(holder=env.holder)))
    result = env.claims.claim(SITE, "AB-1")
    assert result.held and result.recovered
    assert env.calls("claims")[0].argv[:3] == ("claims", "--holder", env.holder)
    assert [r["result"] for r in env.audit()] == ["attempted", "unknown"]
    assert env.audit()[1]["changed"] is None


def test_unknown_claim_outcome_with_no_entry_is_not_held_and_safe_to_retry(env: Env) -> None:
    env.fakes.fail_exit("ticket-queue", 12, "claim")
    env.fakes.respond("ticket-queue", "claims", payload=listing())
    result = env.claims.claim(SITE, "AB-1")
    assert (result.status, result.recovered) == ("failed", True)


def test_unknown_claim_outcome_with_an_unreadable_listing_stays_unresolved(env: Env) -> None:
    env.fakes.fail_exit("ticket-queue", 12, "claim")
    env.fakes.fail_exit("ticket-queue", 12, "claims")
    result = env.claims.claim(SITE, "AB-1")
    assert (result.status, result.recovered) == ("failed", False)


def test_unknown_outcome_matches_a_moved_ticket_by_its_old_key(env: Env) -> None:
    env.fakes.fail_exit("ticket-queue", 12, "claim")
    env.fakes.respond(
        "ticket-queue",
        "claims",
        payload=listing(entry("NEW-5", holder=env.holder, requested=("AB-1",))),
    )
    assert env.claims.claim(SITE, "AB-1").held


def test_an_answer_that_is_not_json_is_an_unknown_outcome(env: Env) -> None:
    env.fakes.fail_exit("ticket-queue", 0, "claim", stdout="not json")
    env.fakes.respond("ticket-queue", "claims", payload=listing())
    assert env.claims.claim(SITE, "AB-1").status == "failed"
    assert env.calls("claims")


def test_a_definite_failure_is_not_resolved_by_listing(env: Env) -> None:
    env.fakes.fail_error("ticket-queue", 10, "not_found", command="claim")
    assert env.claims.claim(SITE, "AB-1").status == "failed"
    assert env.calls("claims") == []


def test_next_claim_reports_the_claimed_ticket(env: Env) -> None:
    env.fakes.respond("ticket-queue", "next", payload=next_answer("CD-3", holder=env.holder))
    result = env.claims.next_claim(board="zeta", refused_keys=["AB-1"])
    assert result.held and result.claim is not None and result.claim["key"] == "CD-3"
    argv = env.calls("next")[0].argv
    assert argv[:4] == ("next", "--claim", "--holder", env.holder)
    assert argv[argv.index("--board") + 1] == "zeta"
    assert argv[argv.index("--query") + 1] == "key NOT IN ('AB-1')"
    attempted = env.audit()[0]
    assert (attempted["action"], attempted["target"]) == ("claim", "next")


def test_next_claim_with_no_candidate_is_empty(env: Env) -> None:
    env.fakes.respond("ticket-queue", "next", sample="next/claim-empty", code=22)
    assert env.claims.next_claim().status == "empty"


def test_next_claim_rejects_a_bad_board_before_calling(env: Env) -> None:
    with pytest.raises(ClaimError):
        env.claims.next_claim(board="zeta --force")
    assert env.fakes.calls() == []


def test_unknown_next_outcome_with_one_new_claim_adopts_it(env: Env) -> None:
    env.fakes.fail_exit("ticket-queue", 12, "next")
    env.fakes.respond(
        "ticket-queue",
        "claims",
        payload=listing(
            entry("OLD-1", holder=env.holder),
            entry("NEW-2", holder=env.holder, claimed_ago=0),
        ),
    )
    result = env.claims.next_claim(owned={f"{SITE}:OLD-1"})
    assert result.held and result.recovered
    assert result.claim is not None and result.claim["key"] == "NEW-2"


def test_unknown_next_outcome_with_no_new_claim_is_safe_to_retry(env: Env) -> None:
    env.fakes.fail_exit("ticket-queue", 12, "next")
    env.fakes.respond("ticket-queue", "claims", payload=listing(entry("OLD-1", holder=env.holder)))
    result = env.claims.next_claim(owned={f"{SITE}:old-1"})
    assert (result.status, result.recovered) == ("failed", True)


def test_unknown_next_outcome_with_several_new_claims_is_ambiguous(env: Env) -> None:
    env.fakes.fail_exit("ticket-queue", 12, "next")
    env.fakes.respond(
        "ticket-queue",
        "claims",
        payload=listing(
            entry("A-1", holder=env.holder, claimed_ago=0),
            entry("B-2", holder=env.holder, claimed_ago=0),
        ),
    )
    result = env.claims.next_claim()
    assert result.status == "failed" and len(result.ambiguous) == 2


def test_unknown_next_outcome_with_an_incomplete_listing_proves_nothing(env: Env) -> None:
    env.fakes.fail_exit("ticket-queue", 12, "next")
    env.fakes.respond("ticket-queue", "claims", payload=listing(complete=False))
    result = env.claims.next_claim()
    assert (result.status, result.recovered, result.ambiguous) == ("failed", False, ())


def test_a_listing_never_shows_another_holders_claim_as_ours(env: Env) -> None:
    env.fakes.respond(
        "ticket-queue", "claims", payload=listing(entry("A-1", holder="ticket-work:x:" + "a" * 26))
    )
    assert env.claims.holder_claims().entries == ()


# --- release ----------------------------------------------------------------------------------


def test_plain_release_names_the_holder_and_never_forces(env: Env) -> None:
    result = env.claims.release(SITE, "AB-1", ReleaseMode.PLAIN)
    assert result.status == "released" and result.gone
    argv = env.calls("release")[0].argv
    assert argv[:6] == ("release", "AB-1", "--site", SITE, "--holder", env.holder)
    assert "--failed" not in argv and "--force" not in argv
    assert env.audit()[0]["action"] == "claim_release"


def test_failed_release_adds_the_failed_flag_and_never_forces(env: Env) -> None:
    env.claims.release(SITE, "AB-1", ReleaseMode.FAILED)
    argv = env.calls("release")[0].argv
    assert "--failed" in argv and "--force" not in argv


def test_release_mode_none_sends_nothing(env: Env) -> None:
    result = env.claims.release(SITE, "AB-1", ReleaseMode.NONE)
    assert result.gone and env.fakes.calls() == [] and env.audit() == []


def test_release_of_an_unclaimed_ticket_is_unchanged(env: Env) -> None:
    env.fakes.respond("ticket-queue", "release", sample="release/unchanged")
    assert env.claims.release(SITE, "AB-1").status == "unchanged"


def test_a_release_refused_for_a_foreign_claim_leaves_nothing_of_ours(env: Env) -> None:
    env.fakes.fail_error("ticket-queue", 20, "refused", reason="claimed", command="release")
    result = env.claims.release(SITE, "AB-1")
    assert (result.status, result.gone) == ("refused", True)


def test_unknown_release_outcome_is_resolved_by_the_listing(env: Env) -> None:
    env.fakes.fail_exit("ticket-queue", 12, "release")
    env.fakes.respond("ticket-queue", "claims", payload=listing())
    result = env.claims.release(SITE, "AB-1")
    assert (result.status, result.recovered) == ("released", True)


def test_unknown_release_with_the_claim_still_listed_is_failed(env: Env) -> None:
    env.fakes.fail_exit("ticket-queue", 12, "release")
    env.fakes.respond("ticket-queue", "claims", payload=listing(entry(holder=env.holder)))
    assert env.claims.release(SITE, "AB-1").status == "failed"


def test_unknown_release_with_an_unreadable_or_incomplete_listing_is_failed(env: Env) -> None:
    env.fakes.fail_exit("ticket-queue", 12, "release")
    env.fakes.respond("ticket-queue", "claims", payload=listing(complete=False), nth=1)
    assert env.claims.release(SITE, "AB-1").status == "failed"
    env.fakes.fail_exit("ticket-queue", 12, "claims")
    assert env.claims.release(SITE, "AB-1").status == "failed"


# --- the store owner of the claim state ---------------------------------------------------------


def test_store_writers_refuse_to_run_outside_a_transaction(env: Env) -> None:
    wid = env.item()
    with pytest.raises(StateError):
        cl.store_claim(env.store.conn, wid, claim_answer(holder=env.holder)["claim"])
    with pytest.raises(StateError):
        cl.mark_released(env.store.conn, wid)


def test_mark_released_and_store_claim_agree_on_cleanup_claim(env: Env) -> None:
    wid = env.item(cleanup_claim="released")
    lease = env.leases.acquire("ticket", wid, timeout=1)
    with lease, env.store.transaction(lease) as conn:
        cl.store_claim(conn, wid, claim_answer(holder=env.holder)["claim"])
        assert cl.held_work_ids(conn) == {wid}
        cl.mark_released(conn, wid)
        assert cl.held_work_ids(conn) == set()
    assert env.row(wid)["claim"] is None


def test_a_renewal_does_not_move_updated_but_a_new_hold_does(env: Env) -> None:
    held = env.item("AB-1", updated="2026-12-07T10:00:00Z")
    free = env.item("AB-2", cleanup_claim="released", updated="2026-12-07T10:00:00Z")
    claim = claim_answer(holder=env.holder)["claim"]
    with env.store.transaction() as conn:
        cl.store_claim(conn, held, claim)
        cl.store_claim(conn, free, claim)
    assert env.row(held)["updated"] == "2026-12-07T10:00:00Z"
    assert env.row(free)["updated"] == ts(NOW)


# --- the sync step: renewal, re-take, release ---------------------------------------------------


def _listing(env: Env, *entries: dict[str, Any], **kw: Any) -> None:
    env.fakes.respond("ticket-queue", "claims", payload=listing(*entries, **kw))


def test_a_claim_with_plenty_of_life_is_not_renewed_but_refreshed(env: Env) -> None:
    wid = env.item()
    _listing(env, entry(holder=env.holder, remaining=10_000))
    report = run_step(env.store, env.leases, env.claims)
    assert env.writes() == [] and report.errors == []
    assert env.row(wid)["claim"] is not None and env.row(wid)["cleanup_claim"] == "held"


def test_a_claim_below_the_threshold_is_renewed(env: Env) -> None:
    wid = env.item()
    _listing(env, entry(holder=env.holder, remaining=3000, ttl=14_400))
    env.fakes.respond(
        "ticket-queue", "claim", payload=claim_answer(holder=env.holder, renewed=True)
    )
    report = run_step(env.store, env.leases, env.claims)
    (call,) = env.calls("claim")
    assert "--renew" in call.argv and report.renewed == [wid]
    assert env.row(wid)["claim"] is not None


def test_renewal_follows_the_clock(env: Env) -> None:
    env.item()
    _listing(env, entry(holder=env.holder, remaining=10_000))
    run_step(env.store, env.leases, env.claims)
    assert env.writes() == []
    env.clock.advance(3000)
    env.fakes.respond(
        "ticket-queue", "claim", payload=claim_answer(holder=env.holder, renewed=True)
    )
    run_step(env.store, env.leases, env.claims)
    assert len(env.calls("claim")) == 1


@pytest.mark.parametrize("phase", ["pending", "starting", "working", "in_review", "merged"])
def test_renewal_covers_active_and_merged_items(env: Env, phase: str) -> None:
    env.item(phase=phase)
    _listing(env, entry(holder=env.holder, remaining=100))
    env.fakes.respond(
        "ticket-queue", "claim", payload=claim_answer(holder=env.holder, renewed=True)
    )
    run_step(env.store, env.leases, env.claims)
    assert len(env.calls("claim")) == 1


def test_an_applying_item_is_left_to_its_command(env: Env) -> None:
    env.item(phase="applying")
    _listing(env, entry(holder=env.holder, remaining=100))
    run_step(env.store, env.leases, env.claims)
    assert env.writes() == []


def test_a_released_item_is_not_renewed(env: Env) -> None:
    env.item(phase="working", cleanup_claim="released")
    _listing(env)
    run_step(env.store, env.leases, env.claims)
    assert env.writes() == []


def test_a_hidden_entry_is_renewed_like_any_other(env: Env) -> None:
    env.item("AB-9")
    _listing(env, hidden("AB-9"))
    env.fakes.respond(
        "ticket-queue", "claim", payload=claim_answer("AB-9", holder=env.holder, renewed=True)
    )
    report = run_step(env.store, env.leases, env.claims)
    assert report.renewed == [f"{SITE}:AB-9"]


def test_a_moved_claim_is_renewed_with_the_canonical_key_and_the_item_updated(env: Env) -> None:
    wid = env.item("AB-1")
    _listing(env, entry("NEW-7", holder=env.holder, requested=("AB-1",), state="moved"))
    env.fakes.respond(
        "ticket-queue",
        "claim",
        payload=claim_answer("NEW-7", holder=env.holder, renewed=True, state="moved"),
    )
    run_step(env.store, env.leases, env.claims)
    assert env.calls("claim")[0].argv[1] == "NEW-7"
    row = env.row(wid)
    assert (row["key"], row["id"]) == ("NEW-7", wid)
    assert row["requested_keys"] == '["AB-1"]'


def test_a_lapsed_claim_is_retaken_at_once(env: Env) -> None:
    wid = env.item(attention="[]")
    _listing(env)
    env.fakes.respond("ticket-queue", "claim", payload=claim_answer(holder=env.holder))
    report = run_step(env.store, env.leases, env.claims)
    (call,) = env.calls("claim")
    assert "--renew" not in call.argv and report.retaken == [wid]
    assert env.row(wid)["cleanup_claim"] == "held" and env.row(wid)["claim"] is not None


def test_a_renewal_refused_not_held_falls_back_to_a_retake(env: Env) -> None:
    wid = env.item()
    _listing(env, entry(holder=env.holder, remaining=100))
    env.fakes.fail_error(
        "ticket-queue", 20, "refused", reason="not_held", command="claim", argv_has=("--renew",)
    )
    env.fakes.respond("ticket-queue", "claim", payload=claim_answer(holder=env.holder))
    report = run_step(env.store, env.leases, env.claims)
    assert ["--renew" in c.argv for c in env.calls("claim")] == [True, False]
    assert report.retaken == [wid] and env.attention(wid) == []


@pytest.mark.parametrize("reason", ["claimed", "done", "gone", "skipped", "hidden"])
def test_a_refused_retake_of_an_active_item_sets_claim_lost(env: Env, reason: str) -> None:
    wid = env.item()
    _listing(env)
    env.fakes.fail_error("ticket-queue", 20, "refused", reason=reason, command="claim")
    report = run_step(env.store, env.leases, env.claims)
    assert report.lost == [wid] and env.attention(wid) == ["claim_lost"]
    assert env.row(wid)["cleanup_claim"] == "held"  # retried at the next sync
    assert env.calls("release") == []  # a claim that is not ours is never released


def test_claim_lost_clears_when_the_claim_is_held_again(env: Env) -> None:
    wid = env.item()
    _listing(env)
    env.fakes.fail_error("ticket-queue", 20, "refused", reason="claimed", command="claim", nth=1)
    run_step(env.store, env.leases, env.claims)
    assert env.attention(wid) == ["claim_lost"]
    env.fakes.respond("ticket-queue", "claim", payload=claim_answer(holder=env.holder))
    run_step(env.store, env.leases, env.claims)
    assert env.attention(wid) == []


def test_claim_lost_clears_when_a_listing_shows_the_claim_again(env: Env) -> None:
    """The window after a successful re-take and before the store write: the next step sees the
    claim listed and repairs the item without another write."""
    wid = env.item()
    env.fakes.respond("ticket-queue", "claims", payload=listing(), nth=1)
    env.fakes.fail_error("ticket-queue", 20, "refused", reason="claimed", command="claim", nth=1)
    run_step(env.store, env.leases, env.claims)
    env.fakes.respond("ticket-queue", "claims", payload=listing(entry(holder=env.holder)), nth=1)
    run_step(env.store, env.leases, env.claims)
    assert env.attention(wid) == [] and len(env.calls("claim")) == 1


def test_a_refused_retake_of_a_merged_item_releases_locally_without_attention(env: Env) -> None:
    wid = env.item(phase="merged", cleanup_teardown="pending")
    _listing(env)
    env.fakes.fail_error("ticket-queue", 20, "refused", reason="done", command="claim")
    run_step(env.store, env.leases, env.claims)
    assert env.row(wid)["cleanup_claim"] == "released" and env.attention(wid) == []
    assert env.calls("release") == []


@pytest.mark.parametrize("reason", ["gone", "hidden"])
def test_a_renewal_refused_gone_or_hidden_diverges_and_releases_once(env: Env, reason: str) -> None:
    wid = env.item()
    _listing(env, entry(holder=env.holder, remaining=100))
    env.fakes.fail_error(
        "ticket-queue", 20, "refused", reason=reason, command="claim", argv_has=("--renew",)
    )
    report = run_step(env.store, env.leases, env.claims)
    assert report.diverged == [wid] and env.attention(wid) == ["ticket_diverged"]
    assert env.row(wid)["cleanup_claim"] == "released"
    (rel,) = env.calls("release")
    assert "--failed" not in rel.argv and "--force" not in rel.argv
    assert len(env.calls("claim")) == 1  # no re-take after a divergence
    run_step(env.store, env.leases, env.claims)  # excluded from renewal from then on
    assert len(env.calls("claim")) == 1


def test_a_diverged_merged_item_releases_without_attention(env: Env) -> None:
    wid = env.item(phase="merged")
    _listing(env, entry(holder=env.holder, remaining=100))
    env.fakes.fail_error(
        "ticket-queue", 20, "refused", reason="gone", command="claim", argv_has=("--renew",)
    )
    run_step(env.store, env.leases, env.claims)
    assert env.attention(wid) == [] and env.row(wid)["cleanup_claim"] == "released"


@pytest.mark.parametrize(
    "fields",
    [{"phase": "stopped"}, {"phase": "merged"}, {"cleanup_claim": "released"}],
    ids=["stopped", "merged", "claim-released"],
)
def test_diverge_judges_only_an_active_item_that_holds_its_claim(
    env: Env, fields: dict[str, Any]
) -> None:
    wid = env.item(**fields)
    with env.leases.acquire("ticket", wid, timeout=0.0) as lease:
        report = cl.StepReport()
        assert cl.diverge(env.store, lease, env.claims, wid, "gone", report) is False
    assert env.calls("release") == [] and env.attention(wid) == []


def test_a_merged_item_with_a_leftover_divergence_mark_is_renewed_not_released(env: Env) -> None:
    """The release of a half-done divergence belongs to an Active item: the mark is cleared when
    an item leaves the Active phases, and a merged item that still shows it keeps its claim for
    the cleanup."""
    wid = env.item(phase="merged")
    env.store.conn.execute(
        "UPDATE work_items SET attention = ? WHERE id = ?",
        ('[{"reason": "ticket_diverged", "detail": null, "since": "2026-12-01T00:00:00Z"}]', wid),
    )
    env.store.conn.commit()
    _listing(env, entry(holder=env.holder, remaining=100))
    env.fakes.respond(
        "ticket-queue", "claim", payload=claim_answer(holder=env.holder, renewed=True)
    )
    report = run_step(env.store, env.leases, env.claims)
    assert report.renewed == [wid] and env.calls("release") == []


def test_a_renewal_whose_answer_was_lost_is_checked_and_not_counted(env: Env) -> None:
    wid = env.item()
    _listing(env, entry(holder=env.holder, remaining=100))
    env.fakes.fail_exit("ticket-queue", 12, "claim")
    report = run_step(env.store, env.leases, env.claims)
    assert report.renewed == [] and report.errors == []  # still held; due again next time
    assert env.row(wid)["cleanup_claim"] == "held" and env.attention(wid) == []


def test_a_transient_renewal_failure_changes_nothing(env: Env) -> None:
    wid = env.item()
    env.fakes.respond(
        "ticket-queue", "claims", payload=listing(entry(holder=env.holder, remaining=100)), nth=1
    )
    env.fakes.respond("ticket-queue", "claims", payload=listing(), nth=2)
    env.fakes.fail_exit("ticket-queue", 12, "claim")
    report = run_step(env.store, env.leases, env.claims)
    assert [e["code"] for e in report.errors] == ["renew_failed"]
    assert env.row(wid)["cleanup_claim"] == "held" and env.attention(wid) == []
    assert env.calls("release") == []


def test_one_failing_item_does_not_stop_the_others(env: Env) -> None:
    bad = env.item("AB-1")
    good = env.item("AB-2")
    both = listing(
        entry("AB-1", holder=env.holder, remaining=100),
        entry("AB-2", holder=env.holder, remaining=100),
    )
    env.fakes.respond("ticket-queue", "claims", payload=both, nth=1)
    env.fakes.respond(
        "ticket-queue",
        "claims",
        payload=listing(entry("AB-2", holder=env.holder, remaining=100)),
        nth=2,
    )
    env.fakes.fail_exit("ticket-queue", 12, "claim", argv_has=("AB-1",))
    env.fakes.respond(
        "ticket-queue", "claim", payload=claim_answer("AB-2", holder=env.holder, renewed=True)
    )
    report = run_step(env.store, env.leases, env.claims)
    assert report.renewed == [good] and [e["work_id"] for e in report.errors] == [bad]


def test_a_held_ticket_lease_skips_the_item(env: Env) -> None:
    wid = env.item()
    _listing(env, entry(holder=env.holder, remaining=100))
    with env.leases.acquire("ticket", wid, timeout=1):
        report = run_step(env.store, env.leases, env.claims)
    assert report.lease_held == [wid] and env.writes() == []


def test_an_unreadable_listing_does_nothing(env: Env) -> None:
    """A failed read is never a lapsed claim: nothing is re-taken or released."""
    env.item("AB-1")
    env.item("AB-2", phase="stopped", updated="2026-12-01T00:00:00Z")
    env.fakes.fail_exit("ticket-queue", 12, "claims")
    report = run_step(env.store, env.leases, env.claims)
    assert [e["code"] for e in report.errors] == ["claims_unreadable"] and env.writes() == []


def test_an_incomplete_listing_does_nothing(env: Env) -> None:
    env.item("AB-1")
    _listing(env, complete=False)
    report = run_step(env.store, env.leases, env.claims)
    assert [e["code"] for e in report.errors] == ["claims_incomplete"] and env.writes() == []


# --- release of finished items and the orphan sweep ---------------------------------------------


@pytest.mark.parametrize("phase", ["stopped", "failed"])
def test_a_finished_item_holding_a_claim_is_released_after_orphan_after(
    env: Env, phase: str
) -> None:
    wid = env.item(phase=phase, updated=ts(NOW - timedelta(minutes=16)))
    _listing(env, entry(holder=env.holder))
    report = run_step(env.store, env.leases, env.claims)
    assert report.released == 1 and env.row(wid)["cleanup_claim"] == "released"
    (rel,) = env.calls("release")
    assert "--failed" not in rel.argv and "--force" not in rel.argv
    assert env.calls("claim") == []  # never renewed or re-taken


def test_a_finished_item_inside_the_grace_keeps_its_claim(env: Env) -> None:
    wid = env.item(phase="stopped", updated=ts(NOW - timedelta(minutes=15)))
    _listing(env, entry(holder=env.holder))
    run_step(env.store, env.leases, env.claims)
    assert env.row(wid)["cleanup_claim"] == "held" and env.calls("release") == []
    env.clock.advance(1)
    run_step(env.store, env.leases, env.claims)
    assert env.row(wid)["cleanup_claim"] == "released"


def test_a_finished_item_with_a_held_lease_is_not_released(env: Env) -> None:
    wid = env.item(phase="failed", updated=ts(NOW - timedelta(hours=2)))
    _listing(env, entry(holder=env.holder))
    with env.leases.acquire("ticket", wid, timeout=1):
        run_step(env.store, env.leases, env.claims)
    assert env.calls("release") == []


def test_a_failed_release_keeps_the_item_held_for_the_next_sync(env: Env) -> None:
    wid = env.item(phase="stopped", updated=ts(NOW - timedelta(hours=2)))
    _listing(env, entry(holder=env.holder))
    env.fakes.fail_exit("ticket-queue", 12, "release", nth=1)
    report = run_step(env.store, env.leases, env.claims)
    assert env.row(wid)["cleanup_claim"] == "held" and report.errors
    run_step(env.store, env.leases, env.claims)
    assert env.row(wid)["cleanup_claim"] == "released"


def test_a_released_finished_item_whose_claim_is_gone_is_just_marked(env: Env) -> None:
    wid = env.item(phase="stopped", updated=ts(NOW - timedelta(hours=2)))
    _listing(env)
    env.fakes.respond("ticket-queue", "release", sample="release/unchanged")
    run_step(env.store, env.leases, env.claims)
    assert env.row(wid)["cleanup_claim"] == "released"


def test_the_sweep_releases_an_old_claim_with_no_item(env: Env) -> None:
    _listing(env, entry("ZZ-9", holder=env.holder, renewed_ago=16 * 60))
    report = run_step(env.store, env.leases, env.claims)
    assert report.released == 1
    assert env.calls("release")[0].argv[1] == "ZZ-9"


def test_the_sweep_ages_from_the_last_renewal(env: Env) -> None:
    _listing(env, entry("ZZ-9", holder=env.holder, renewed_ago=15 * 60))
    run_step(env.store, env.leases, env.claims)
    assert env.calls("release") == []
    env.clock.advance(1)
    run_step(env.store, env.leases, env.claims)
    assert len(env.calls("release")) == 1


def test_the_sweep_releases_a_claim_of_an_item_that_says_released(env: Env) -> None:
    wid = env.item(cleanup_claim="released", phase="stopped")
    _listing(env, entry(holder=env.holder, renewed_ago=3600))
    run_step(env.store, env.leases, env.claims)
    assert len(env.calls("release")) == 1 and env.row(wid)["cleanup_claim"] == "released"


def test_the_sweep_never_touches_a_claim_an_item_holds(env: Env) -> None:
    env.item(phase="working")
    _listing(env, entry(holder=env.holder, renewed_ago=3600, remaining=10_000))
    run_step(env.store, env.leases, env.claims)
    assert env.calls("release") == []


def test_the_sweep_skips_a_claim_whose_ticket_lease_is_held(env: Env) -> None:
    _listing(env, entry("ZZ-9", holder=env.holder, renewed_ago=3600))
    with env.leases.acquire("ticket", f"{SITE}:ZZ-9", timeout=1):
        report = run_step(env.store, env.leases, env.claims)
    assert env.calls("release") == [] and report.lease_held


def test_the_sweep_never_releases_the_claim_of_another_holder(env: Env) -> None:
    other = "ticket-work:other:" + "b" * 26
    env.fakes.respond(
        "ticket-queue",
        "claims",
        payload=listing(
            entry("ZZ-9", holder=other, renewed_ago=7200),
            entry("ZZ-8", holder=env.holder, renewed_ago=7200),
        ),
    )
    run_step(env.store, env.leases, env.claims)
    assert [c.argv[1] for c in env.calls("release")] == ["ZZ-8"]


def test_the_sweep_leaves_a_hidden_claim_to_its_ttl(env: Env) -> None:
    _listing(env, hidden("ZZ-9"))
    run_step(env.store, env.leases, env.claims)
    assert env.calls("release") == []


def test_the_sweep_does_not_release_a_claim_stored_by_a_start_after_the_listing(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the ticket lease the item is read again: a start that stored it meanwhile wins."""
    _listing(env, entry("ZZ-9", holder=env.holder, renewed_ago=3600))
    real = cl._lease  # pyright: ignore[reportPrivateUsage]

    def lease_then_store(leases: Any, work_id: str, report: Any) -> Any:
        taken = real(leases, work_id, report)
        env.item("ZZ-9", phase="starting")  # the start commits between listing and lease
        return taken

    monkeypatch.setattr(cl, "_lease", lease_then_store)
    run_step(env.store, env.leases, env.claims)
    assert env.calls("release") == []


# --- agreement: renewal, re-take and the sweep all read cleanup.claim --------------------------


def test_renew_retake_and_sweep_agree_on_ownership(env: Env) -> None:
    held = env.item("AB-1")  # held and listed: renewed
    lapsed = env.item("AB-2")  # held, not listed: re-taken
    freed = env.item("AB-3", cleanup_claim="released")  # released but listed: swept
    _listing(
        env,
        entry("AB-1", holder=env.holder, remaining=100),
        entry("AB-3", holder=env.holder, renewed_ago=7200),
    )
    env.fakes.respond(
        "ticket-queue",
        "claim",
        payload=claim_answer("AB-1", holder=env.holder, renewed=True),
        argv_has=("AB-1",),
    )
    env.fakes.respond(
        "ticket-queue", "claim", payload=claim_answer("AB-2", holder=env.holder), argv_has=("AB-2",)
    )
    report = run_step(env.store, env.leases, env.claims)
    assert (report.renewed, report.retaken) == ([held], [lapsed])
    assert [c.argv[1] for c in env.calls("release")] == ["AB-3"]
    assert env.row(freed)["cleanup_claim"] == "released"
    assert cl.held_work_ids(env.store.conn) == {held, lapsed}


def test_from_config_reads_the_claim_settings(env: Env) -> None:
    class Cfg:
        values = {"claim.ttl": "3h", "claim.renew_below": 0.25, "claim.orphan_after": "20m"}

        def effective(self, key: str) -> Any:
            return self.values[key]

    built = cl.Claims.from_config(Cfg(), env.claims.gateway, env.state_dir, env.holder, actor="a")
    assert (built.ttl, built.renew_below, built.orphan_after) == ("3h", 0.25, timedelta(minutes=20))


# --- round 1 review fixes ----------------------------------------------------------------------


def test_next_claim_never_adopts_the_moved_claim_of_a_held_item(env: Env) -> None:
    """The listing shows the canonical key; the item is known by the key it was started with."""
    add_item(env.store, "main:OLD-1", key="NEW-5", requested_keys='["OLD-1"]')
    env.fakes.fail_exit("ticket-queue", 12, "next")
    _listing(env, entry("NEW-5", holder=env.holder, requested=("OLD-1",), claimed_ago=0))
    result = env.claims.next_claim(owned=cl.held_work_ids(env.store.conn))
    assert result.status == "failed" and not result.held and result.ambiguous == ()


def test_held_work_ids_covers_every_requested_key(env: Env) -> None:
    add_item(env.store, "main:OLD-1", key="NEW-5", requested_keys='["OLD-1", "mid-2"]')
    assert cl.held_work_ids(env.store.conn) == {
        f"{SITE}:OLD-1",
        f"{SITE}:NEW-5",
        f"{SITE}:MID-2",
    }


def test_next_claim_does_not_adopt_an_older_entry_of_the_same_holder(env: Env) -> None:
    """A lone entry that was claimed before the call began is not this call's claim."""
    env.fakes.fail_exit("ticket-queue", 12, "next")
    _listing(env, entry("ZZ-1", holder=env.holder, renewed_ago=600))
    result = env.claims.next_claim()
    assert (result.status, result.recovered, result.ambiguous) == ("failed", True, ())


def test_next_claim_does_not_adopt_an_entry_without_a_claim_time(env: Env) -> None:
    env.fakes.fail_exit("ticket-queue", 12, "next")
    _listing(env, hidden("ZZ-1"))
    assert env.claims.next_claim().status == "failed"


def test_next_claim_adopts_a_claim_landed_in_the_second_the_call_started(env: Env) -> None:
    """claimed_at is truncated to the second, the call start is not: 12:00:00Z >= 12:00:00.400."""
    env.clock.advance(0.4)
    env.fakes.fail_exit("ticket-queue", 12, "next")
    _listing(env, entry("NEW-2", holder=env.holder, claimed_ago=0, now=NOW))
    result = env.claims.next_claim()
    assert result.held and result.recovered
    assert result.claim is not None and result.claim["key"] == "NEW-2"


@pytest.mark.parametrize("bad", ["missing", "garbage"])
def test_next_claim_treats_an_undated_unowned_entry_as_ambiguous(env: Env, bad: str) -> None:
    env.fakes.fail_exit("ticket-queue", 12, "next")
    undated = entry("ZZ-1", holder=env.holder)
    if bad == "missing":
        del undated["claimed_at"]
    else:
        undated["claimed_at"] = "not a time"
    env.fakes.respond("ticket-queue", "claims", payload=listing(undated), validate=False)
    result = env.claims.next_claim()
    assert result.status == "failed" and not result.held
    assert [e.key for e in result.ambiguous] == ["ZZ-1"]


def test_next_claim_ignores_an_undated_entry_it_already_owns(env: Env) -> None:
    env.fakes.fail_exit("ticket-queue", 12, "next")
    undated = entry("ZZ-1", holder=env.holder)
    del undated["claimed_at"]
    env.fakes.respond("ticket-queue", "claims", payload=listing(undated), validate=False)
    result = env.claims.next_claim(owned={f"{SITE}:ZZ-1"})
    assert (result.status, result.ambiguous) == ("failed", ())


@pytest.mark.parametrize("second", ["renewed", "gone"])
def test_the_sweep_rereads_the_claim_under_the_lease(env: Env, second: str) -> None:
    old = entry("ZZ-9", holder=env.holder, renewed_ago=3600)
    renewed = listing(entry("ZZ-9", holder=env.holder, renewed_ago=10))
    again = renewed if second == "renewed" else listing()
    env.fakes.respond("ticket-queue", "claims", payload=listing(old), nth=1)
    env.fakes.respond("ticket-queue", "claims", payload=again, nth=2)
    report = run_step(env.store, env.leases, env.claims)
    assert env.calls("release") == [] and report.released == 0


def test_the_sweep_skips_when_the_reread_fails_or_is_incomplete(env: Env) -> None:
    old = entry("ZZ-9", holder=env.holder, renewed_ago=3600)
    env.fakes.respond("ticket-queue", "claims", payload=listing(old), nth=1)
    env.fakes.respond("ticket-queue", "claims", payload=listing(old, complete=False), nth=2)
    run_step(env.store, env.leases, env.claims)
    assert env.calls("release") == []
    env.fakes.respond("ticket-queue", "claims", payload=listing(old), nth=3)
    env.fakes.fail_exit("ticket-queue", 12, "claims", nth=4)
    run_step(env.store, env.leases, env.claims)
    assert env.calls("release") == []


_BAD_CLAIM = '{"claim": 5}'


def test_a_claim_answer_without_a_usable_claim_is_unknown_and_recovered(env: Env) -> None:
    env.fakes.fail_exit("ticket-queue", 0, "claim", stdout=_BAD_CLAIM)
    _listing(env, entry(holder=env.holder))
    result = env.claims.claim(SITE, "AB-1")
    assert result.held and result.recovered
    assert [r["result"] for r in env.audit()] == ["attempted", "unknown"]


def test_a_renew_answer_without_a_usable_claim_is_unknown(env: Env) -> None:
    env.fakes.fail_exit("ticket-queue", 0, "claim", stdout=_BAD_CLAIM)
    _listing(env)
    result = env.claims.claim(SITE, "AB-1", renew=True)
    assert (result.status, result.recovered, result.call.unknown) == ("failed", True, True)


def test_a_next_answer_without_a_usable_claim_is_settled_by_the_listing(env: Env) -> None:
    env.fakes.fail_exit("ticket-queue", 0, "next", stdout='{"ticket": {}}')
    _listing(env, entry("NEW-2", holder=env.holder, claimed_ago=0))
    result = env.claims.next_claim()
    assert result.held and result.recovered


def test_a_retake_answer_without_a_usable_claim_is_settled_by_the_listing(env: Env) -> None:
    wid = env.item()
    env.fakes.respond("ticket-queue", "claims", payload=listing(), nth=1)
    env.fakes.fail_exit("ticket-queue", 0, "claim", stdout=_BAD_CLAIM)
    env.fakes.respond("ticket-queue", "claims", payload=listing(entry(holder=env.holder)), nth=2)
    report = run_step(env.store, env.leases, env.claims)
    assert report.errors == [] and report.retaken == [] and report.lost == []
    assert env.row(wid)["cleanup_claim"] == "held" and env.attention(wid) == []


def test_a_corrupt_row_does_not_abort_the_step(env: Env) -> None:
    bad = env.item("AB-1")
    good = env.item("AB-2")
    env.store.conn.execute("UPDATE work_items SET key = 'bad key' WHERE id = ?", (bad,))
    _listing(env, entry("AB-2", holder=env.holder, remaining=100))
    env.fakes.respond(
        "ticket-queue", "claim", payload=claim_answer("AB-2", holder=env.holder, renewed=True)
    )
    report = run_step(env.store, env.leases, env.claims)
    assert report.renewed == [good]
    assert [(e["work_id"], e["code"]) for e in report.errors] == [(bad, "invalid_claim")]


def test_a_finished_item_without_a_readable_updated_time_is_not_released(env: Env) -> None:
    wid = env.item(phase="stopped")
    env.store.conn.execute("UPDATE work_items SET updated = 'garbage' WHERE id = ?", (wid,))
    _listing(env, entry(holder=env.holder))
    run_step(env.store, env.leases, env.claims)
    assert env.calls("release") == [] and env.row(wid)["cleanup_claim"] == "held"


def test_a_release_answered_unchanged_is_audited_as_not_changed(env: Env) -> None:
    env.fakes.respond("ticket-queue", "release", sample="release/unchanged")
    env.claims.release(SITE, "AB-1")
    assert env.audit()[1]["changed"] is False


def test_a_release_that_released_is_audited_as_changed(env: Env) -> None:
    env.claims.release(SITE, "AB-1")
    assert env.audit()[1]["changed"] is True


def test_the_same_key_on_another_site_is_not_our_item_or_our_claim(env: Env) -> None:
    wid = env.item("AB-1")
    _listing(env, entry("AB-1", holder=env.holder, site="other", remaining=100, renewed_ago=10))
    env.fakes.respond("ticket-queue", "claim", payload=claim_answer(holder=env.holder))
    report = run_step(env.store, env.leases, env.claims)
    (call,) = env.calls("claim")
    assert call.argv[call.argv.index("--site") + 1] == SITE and "--renew" not in call.argv
    assert report.retaken == [wid] and env.calls("release") == []


def test_an_old_claim_of_another_site_is_swept_without_touching_the_held_item(env: Env) -> None:
    wid = env.item("AB-1")
    _listing(
        env,
        entry("AB-1", holder=env.holder, remaining=10_000),
        entry("AB-1", holder=env.holder, site="other", renewed_ago=7200),
    )
    run_step(env.store, env.leases, env.claims)
    (rel,) = env.calls("release")
    assert rel.argv[rel.argv.index("--site") + 1] == "other"
    assert env.row(wid)["cleanup_claim"] == "held"


def test_find_ignores_the_same_key_on_another_site(env: Env) -> None:
    env.fakes.fail_exit("ticket-queue", 12, "claim")
    _listing(env, entry("AB-1", holder=env.holder, site="other"))
    result = env.claims.claim(SITE, "AB-1")
    assert (result.status, result.recovered) == ("failed", True)


def test_a_failed_release_inside_a_divergence_keeps_the_record_and_the_next_run_finishes(
    env: Env,
) -> None:
    """The attention is recorded before the release: a failed release leaves ``ticket_diverged``
    and the held claim, and the next run releases without a renewal or a re-take."""
    wid = env.item()
    env.fakes.respond(
        "ticket-queue", "claims", payload=listing(entry(holder=env.holder, remaining=100))
    )  # the claim stays listed: the failed release is checked against the listing
    env.fakes.fail_error(
        "ticket-queue", 20, "refused", reason="gone", command="claim", argv_has=("--renew",)
    )
    env.fakes.fail_exit("ticket-queue", 12, "release", nth=1)
    report = run_step(env.store, env.leases, env.claims)
    assert env.row(wid)["cleanup_claim"] == "held" and env.attention(wid) == ["ticket_diverged"]
    assert report.diverged == [] and [e["code"] for e in report.errors] == ["release_failed"]
    report = run_step(env.store, env.leases, env.claims)
    assert report.diverged == [wid] and env.row(wid)["cleanup_claim"] == "released"
    assert len(env.calls("claim")) == 1 and len(env.calls("release")) == 2  # no new claim call


def test_a_failed_release_in_the_sweep_is_an_error_and_nothing_else(env: Env) -> None:
    _listing(env, entry("ZZ-9", holder=env.holder, renewed_ago=3600))
    env.fakes.fail_exit("ticket-queue", 12, "release")
    report = run_step(env.store, env.leases, env.claims)
    assert [e["code"] for e in report.errors] == ["release_failed"] and report.released == 0


def test_an_item_that_changes_before_its_lease_is_not_touched(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    wid = env.item()
    _listing(env, entry(holder=env.holder, remaining=100))
    real = cl._lease  # pyright: ignore[reportPrivateUsage]

    def lease_then_release(leases: Any, work_id: str, report: Any) -> Any:
        taken = real(leases, work_id, report)
        env.store.conn.execute(
            "UPDATE work_items SET cleanup_claim = 'released' WHERE id = ?", (wid,)
        )
        return taken

    monkeypatch.setattr(cl, "_lease", lease_then_release)
    run_step(env.store, env.leases, env.claims)
    assert env.writes() == []


def test_needs_renewal_derives_the_ttl_from_the_renewal_when_ttl_s_is_missing() -> None:
    def parsed(remaining: int, renewed_ago: int) -> cl.Entry:
        raw = {**entry(holder="h", remaining=remaining, renewed_ago=renewed_ago), "ttl_s": None}
        out = cl.parse_entry(raw)
        assert out is not None and out.ttl_s is None
        return out

    assert needs_renewal(parsed(600, 600), 0.5, NOW) is False  # ttl 1200, exactly half
    assert needs_renewal(parsed(599, 600), 0.5, NOW) is True
    assert needs_renewal(parsed(-100, -100), 0.5, NOW) is True  # expiry before renewal: ttl <= 0


def test_needs_renewal_without_ttl_or_renewal_time_renews() -> None:
    raw = {**entry(holder="h"), "ttl_s": None, "renewed_at": None}
    out = cl.parse_entry(raw)
    assert out is not None and needs_renewal(out, 0.5, NOW) is True


def _raising(env: Env, monkeypatch: pytest.MonkeyPatch, *, transient: bool) -> None:
    real = env.claims.gateway.call

    def call(tool: str, args: Any, **kw: Any) -> Any:
        if args[0] == "claim":
            raise LowerFailure(
                code="lower_failed", message="timed out", tool=tool, transient=transient
            )
        return real(tool, args, **kw)

    monkeypatch.setattr(env.claims.gateway, "call", call)


def test_a_transient_gateway_failure_is_an_unknown_outcome(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    _raising(env, monkeypatch, transient=True)
    _listing(env, entry(holder=env.holder))
    result = env.claims.claim(SITE, "AB-1")
    assert result.held and result.recovered and result.call.unknown
    assert [r["result"] for r in env.audit()] == ["attempted", "unknown"]


def test_a_permanent_gateway_failure_is_not_resolved_by_listing(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    _raising(env, monkeypatch, transient=False)
    result = env.claims.claim(SITE, "AB-1")
    assert result.status == "failed" and not result.call.unknown
    assert env.calls("claims") == []
    assert [r["result"] for r in env.audit()] == ["attempted", "failed"]


def test_next_claim_passes_the_configured_ttl(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path, ttl="2h")
    env.fakes.respond("ticket-queue", "next", payload=next_answer("CD-3", holder=env.holder))
    env.claims.next_claim()
    argv = env.calls("next")[0].argv
    assert argv[argv.index("--ttl") + 1] == "2h"
