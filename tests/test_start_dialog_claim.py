"""The claim after a dialog "yes": ``start`` renews it and re-verifies it is still ours before it
applies, because the dialog holds the ticket lease up to 10 minutes and renews nothing."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.claimfix import claim_answer
from tests.fakes import FakeTools
from tests.startfix import KEY, StartEnv
from tests.test_start_apply import ask_env, error_of, released
from tests.test_start_round1 import new_transition_plan, stale_first
from ticket_work.startseams import BasicConfirmation, ConfirmRequest


def dialog_env(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path, answers: list[bool]
) -> StartEnv:
    env = ask_env(monkeypatch, fakes, tmp_path)
    replies = list(answers)

    def ask(request: ConfirmRequest) -> bool:
        return replies.pop(0)

    env.customize(monkeypatch, tty=True, confirmation=BasicConfirmation(dialog=ask))
    return env


def renewals(env: StartEnv) -> list[object]:
    return [c for c in env.calls("ticket-queue", "claim") if "--renew" in c.argv]


def actions(env: StartEnv) -> list[str]:
    return [r["action"] for r in env.audit() if r["result"] != "attempted"]


def test_a_yes_renews_the_claim_before_the_first_write(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = dialog_env(monkeypatch, fakes, tmp_path, [True])
    code, _ = env.start(capsys, f"main:{KEY}")
    assert code == 0
    assert len(renewals(env)) == 1
    order = actions(env)
    assert order.index("claim_renew") < order.index("transition")
    assert released(env) == []


def test_a_claim_lost_during_the_dialog_applies_nothing(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = dialog_env(monkeypatch, fakes, tmp_path, [True])
    fakes.fail_error(
        "ticket-queue", 20, "refused", reason="claimed", command="claim", nth=3, first=True
    )
    fakes.fail_error(
        "ticket-queue",
        20,
        "refused",
        reason="not_held",
        command="claim",
        argv_has=("--renew",),
        first=True,
    )
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 20 and error_of(out)["reason"] == "claim_lost"
    assert error_of(out)["details"] == {"lower_reason": "claimed"}
    assert [c for c in env.calls("ticketctl", "transition") if "--yes" in c.argv] == []
    assert env.row() is None and env.pending() == []
    assert released(env) == []  # the claim is not ours any more
    assert actions(env) == ["claim", "claim_renew", "claim"]
    assert [r["result"] for r in env.audit() if r["result"] != "attempted"][1:] == [
        "failed",
        "failed",
    ]


def test_a_renewal_that_fails_transiently_releases_plainly_and_applies_nothing(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = dialog_env(monkeypatch, fakes, tmp_path, [True])
    fakes.fail_exit("ticket-queue", 12, "claim", argv_has=("--renew",), first=True)
    code, _ = env.start(capsys, f"main:{KEY}")
    assert code == 12
    assert [c for c in env.calls("ticketctl", "transition") if "--yes" in c.argv] == []
    assert len(released(env)) == 1 and "--failed" not in released(env)[0]


def test_a_second_dialog_after_a_stale_ticket_renews_again(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = dialog_env(monkeypatch, fakes, tmp_path, [True, True])
    stale_first(fakes)
    new_transition_plan(fakes)
    code, _ = env.start(capsys, f"main:{KEY}")
    assert code == 0
    assert len(renewals(env)) == 2


@pytest.mark.parametrize("answers", [[False], [True, False]])
def test_a_declined_dialog_renews_nothing_after_the_no(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    answers: list[bool],
) -> None:
    env = dialog_env(monkeypatch, fakes, tmp_path, answers)
    if len(answers) == 2:
        stale_first(fakes)
        new_transition_plan(fakes)
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 20 and error_of(out)["reason"] == "declined"
    assert len(renewals(env)) == len(answers) - 1


def test_a_start_with_no_dialog_renews_nothing(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path)
    code, _ = env.start(capsys, "--yes", f"main:{KEY}")  # row 6: --yes, no dialog
    assert code == 0 and renewals(env) == []


def test_a_pending_start_renews_nothing(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path)  # no terminal: row 8
    code, _ = env.start(capsys, f"main:{KEY}")
    assert code == 13 and renewals(env) == []


def refuse_renewal(fakes: FakeTools, nth: int) -> None:
    fakes.fail_error(
        "ticket-queue",
        20,
        "refused",
        reason="not_held",
        command="claim",
        argv_has=("--renew",),
        nth=nth,
        first=True,
    )


def test_a_refused_renewal_retakes_the_claim_and_applies_with_the_new_claim(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = dialog_env(monkeypatch, fakes, tmp_path, [True])
    refuse_renewal(fakes, 1)
    taken = claim_answer(KEY, holder=env.holder, remaining=7200)
    fakes.respond("ticket-queue", "claim", payload=taken, nth=3, first=True)
    code, _ = env.start(capsys, f"main:{KEY}")
    assert code == 0
    assert len(env.calls("ticket-queue", "claim")) == 3
    assert [c for c in env.calls("ticketctl", "transition") if "--yes" in c.argv] != []
    row = env.row()
    assert row is not None
    assert json.loads(row["claim"])["expires_at"] == taken["claim"]["expires_at"]
    assert released(env) == []


def test_a_claim_lost_in_the_second_dialog_releases_nothing_and_holds_nothing(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = dialog_env(monkeypatch, fakes, tmp_path, [True, True])
    stale_first(fakes)
    new_transition_plan(fakes)
    refuse_renewal(fakes, 2)
    fakes.fail_error(
        "ticket-queue", 20, "refused", reason="claimed", command="claim", nth=4, first=True
    )
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 20 and error_of(out)["reason"] == "claim_lost"
    assert released(env) == []
    assert "claim_release" not in actions(env)
    row = env.row()
    assert row is not None
    assert row["phase"] == "failed" and row["cleanup_claim"] != "held"


def test_another_renewal_failure_in_the_second_dialog_releases_once(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = dialog_env(monkeypatch, fakes, tmp_path, [True, True])
    stale_first(fakes)
    new_transition_plan(fakes)
    fakes.fail_exit("ticket-queue", 12, "claim", argv_has=("--renew",), nth=2, first=True)
    code, _ = env.start(capsys, f"main:{KEY}")
    assert code == 12
    assert len(released(env)) == 1
    row = env.row()
    assert row is not None
    assert row["phase"] == "failed" and row["cleanup_claim"] == "released"


def test_the_renewed_claim_is_stored_after_a_second_dialog(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = dialog_env(monkeypatch, fakes, tmp_path, [True, True])
    stale_first(fakes)
    new_transition_plan(fakes)
    renewed = claim_answer(KEY, holder=env.holder, remaining=7200, renewed=True)
    fakes.respond(
        "ticket-queue", "claim", payload=renewed, argv_has=("--renew",), nth=2, first=True
    )
    code, _ = env.start(capsys, f"main:{KEY}")
    assert code == 0
    row = env.row()
    assert row is not None
    assert json.loads(row["claim"])["expires_at"] == renewed["claim"]["expires_at"]
