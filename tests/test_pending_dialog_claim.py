"""The claim after a dialog "yes" at ``confirm``: renewed and re-verified before anything is
applied, because the dialog holds the ticket lease up to 10 minutes and renews nothing."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest

from tests.claimfix import claim_answer
from tests.confirmfix import person
from tests.fakes import FakeTools
from tests.pendfix import ask_env, make_pending
from tests.startfix import KEY, StartEnv
from tests.test_pending_dialog import confirm_api, writes
from ticket_work.claims import ClaimResult, Claims
from ticket_work.pendingcmd import Confirm
from ticket_work.start import Failure, StartOutput


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    return ask_env(monkeypatch, fakes, tmp_path)


def renewals(env: StartEnv) -> list[object]:
    return [c for c in env.calls("ticket-queue", "claim") if "--renew" in c.argv]


def actions(env: StartEnv) -> list[str]:
    return [r["action"] for r in env.audit() if r["result"] != "attempted"]


def releases(env: StartEnv) -> list[object]:
    return env.calls("ticket-queue", "release")


def refuse_renewal(env: StartEnv, nth: int) -> None:
    env.fakes.fail_error(
        "ticket-queue",
        20,
        "refused",
        reason="not_held",
        command="claim",
        argv_has=("--renew",),
        nth=nth,
        first=True,
    )


def test_a_yes_renews_the_claim_again_before_the_first_write(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    with person([b"y\n"]) as terminal:
        out = confirm_api(env, pid, terminal.path)
    assert isinstance(out, StartOutput) and out.exit_code == 0 and terminal.prompts == 1
    assert len(renewals(env)) == 2  # the live re-check, then after the "yes"
    order = actions(env)
    assert order.index("claim_renew") < order.index("claim_renew", order.index("claim_renew") + 1)
    assert max(i for i, a in enumerate(order) if a == "claim_renew") < order.index("transition")
    assert releases(env) == []


def test_a_claim_lost_during_the_dialog_applies_nothing_and_releases_nothing(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    refuse_renewal(env, 2)  # the renewal after the "yes"
    # nth counts the whole call log of ``claim``, selected by argv only where it says --renew:
    # make_pending's claim is already gone from "from here on", so the calls counted are the live
    # re-check's renewal (1), the one after the "yes" (2, the --renew match above) and the plain
    # claim that follows it (3)
    env.fakes.fail_error(
        "ticket-queue", 20, "refused", reason="claimed", command="claim", nth=3, first=True
    )
    with person([b"y\n"]) as terminal:
        out = confirm_api(env, pid, terminal.path)
    assert isinstance(out, Failure) and out.exit_code == 20 and out.reason == "claim_lost"
    assert out.body["details"] == {"lower_reason": "claimed"}
    assert writes(env) == []
    assert releases(env) == []  # the claim is not ours any more
    assert "claim_release" not in actions(env)
    assert [p["status"] for p in env.pending()] == ["rejected"]
    row = env.row()
    assert row is not None and row["phase"] == "failed" and row["cleanup_claim"] != "held"
    assert row["claim"] is None
    assert [r["result"] for r in env.audit() if r["action"] == "claim"][-1] == "failed"


def test_a_transient_renewal_failure_after_the_yes_leaves_the_record_open(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    # the second --renew call in the log: the live re-check's is the first, this one follows the yes
    env.fakes.fail_exit("ticket-queue", 12, "claim", argv_has=("--renew",), nth=2, first=True)
    with person([b"y\n"]) as terminal:
        out = confirm_api(env, pid, terminal.path)
    assert isinstance(out, Failure) and out.exit_code == 12
    assert writes(env) == [] and releases(env) == []
    assert [p["status"] for p in env.pending()] == ["open"]
    row = env.row()
    assert row is not None and row["phase"] == "pending" and row["cleanup_claim"] == "held"


def test_a_refused_renewal_after_the_yes_retakes_the_claim_and_applies_with_it(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    refuse_renewal(env, 2)
    taken = claim_answer(KEY, holder=env.holder, remaining=7200)
    env.fakes.respond("ticket-queue", "claim", payload=taken, nth=3, first=True)
    with person([b"y\n"]) as terminal:
        out = confirm_api(env, pid, terminal.path)
    assert isinstance(out, StartOutput) and out.exit_code == 0
    assert len(env.calls("ticket-queue", "claim")) == 4 and len(writes(env)) == 1
    row = env.row()
    assert row is not None
    assert json.loads(row["claim"])["expires_at"] == taken["claim"]["expires_at"]
    assert releases(env) == []


@pytest.mark.parametrize("reply", [b"n\n", b"\n", None])
def test_a_declined_dialog_renews_nothing_after_the_no(
    env: StartEnv, capsys: pytest.CaptureFixture[str], reply: bytes | None
) -> None:
    pid = make_pending(env, capsys)
    with person([reply]) as terminal:
        out = confirm_api(env, pid, terminal.path, timeout=0.5)
    assert isinstance(out, Failure) and out.reason == "declined"
    assert len(renewals(env)) == 1  # only the live re-check before the dialog
    assert writes(env) == []


def test_yes_without_a_dialog_renews_only_at_the_live_recheck(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    with person([]) as terminal:
        out = confirm_api(env, pid, terminal.path, yes=True)
    assert isinstance(out, StartOutput) and out.exit_code == 0 and terminal.prompts == 0
    assert len(renewals(env)) == 1


def test_another_permanent_refusal_after_the_yes_still_releases_plainly(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    pid = make_pending(env, capsys)
    real: Any = Confirm._renew_claim  # pyright: ignore[reportPrivateUsage]
    calls: list[int] = []

    def renew(self: Confirm, start: Any, cand: Any) -> None:
        calls.append(1)
        if len(calls) == 2:  # the renewal after the "yes"
            raise Failure.own(20, "refused", "gone", reason="precondition_failed")
        real(self, start, cand)

    monkeypatch.setattr(Confirm, "_renew_claim", renew)
    with person([b"y\n"]) as terminal:
        out = confirm_api(env, pid, terminal.path)
    assert isinstance(out, Failure) and out.reason == "precondition_failed"
    assert writes(env) == []
    assert len(releases(env)) == 1  # only claim_lost skips the release
    assert [p["status"] for p in env.pending()] == ["rejected"]


def test_a_renewal_after_the_yes_without_a_claim_object_is_a_failure(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    pid = make_pending(env, capsys)
    real: Any = Claims.claim
    calls: list[int] = []

    def claim(self: Claims, *args: Any, **kwargs: Any) -> ClaimResult:
        result: ClaimResult = real(self, *args, **kwargs)
        calls.append(1)
        if len(calls) == 2:  # the renewal after the "yes": held, but no claim object
            return dataclasses.replace(result, claim=None)
        return result

    monkeypatch.setattr(Claims, "claim", claim)
    with person([b"y\n"]) as terminal:
        out = confirm_api(env, pid, terminal.path)
    assert isinstance(out, Failure) and out.exit_code == 12
    assert writes(env) == []
    row = env.row()
    assert row is not None and row["phase"] == "pending"
    assert json.loads(row["claim"]) is not None
