"""ticketctl's ``before_confirm`` gate (docs/interface.md, Before-confirm gate).

Before ticket-work asks a person (matrix row 7) or records a pending record because nobody can be
asked (rows 5 and 8), it asks ticketctl's hooks for their answer with ``--dry-run --run-hooks``:
a veto is a clean refusal that never reaches the question, an escalation is a pending record
(``escalated_by: ticketctl``), anything else fails closed. The answer is advisory: the real write
runs its own hooks again."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.autofix import ASK, claims, run_auto
from tests.confirmfix import person
from tests.fakes import Call, FakeTools
from tests.pendfix import confirm, make_pending, run
from tests.rulesfix import (
    PR,
    attention,
    outcomes,
    rules_env,
    run_sync,
    seed,
    table,
    writes,
)
from tests.startfix import (
    KEY,
    SHA_T,
    SHA_T2,
    TRANSITION_STEPS,
    StartEnv,
    install_outbox_spy,
    make_env,
    plan_doc,
)
from tests.test_confirm_start import at_terminal
from tests.test_pending_dialog import confirm_api
from tests.test_start_apply import (
    ASK_STARTED,
    error_of,
    hook,
    released,
    script,
)
from ticket_work.start import Failure


@pytest.fixture(autouse=True)
def spy_outbox(monkeypatch: pytest.MonkeyPatch) -> None:
    install_outbox_spy(monkeypatch)


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    env = make_env(monkeypatch, fakes, tmp_path, started=ASK_STARTED)
    env.prime()
    return env


def prechecks(env: StartEnv) -> list[Call]:
    return [c for c in env.calls("ticketctl", "transition") if "--run-hooks" in c.argv]


def real_writes(env: StartEnv) -> list[Call]:
    return [c for c in env.calls("ticketctl", "transition") if "--yes" in c.argv]


def veto(
    env: StartEnv, stderr: str = "not today", *, validate: bool = True, **details: Any
) -> None:
    env.fakes.fail_error(
        "ticketctl",
        11,
        "vetoed",
        "a hook vetoed the plan (dry run)",
        "transition",
        argv_has=("--run-hooks",),
        first=True,
        validate=validate,
        details={"hook": "pre-transition", "hook_stderr": stderr, **details},
    )


def escalate(env: StartEnv) -> None:
    env.fakes.fail_error(
        "ticketctl",
        13,
        "escalated",
        "a hook escalated the plan (dry run)",
        "transition",
        argv_has=("--run-hooks",),
        first=True,
        details={"hook": "pre-transition", "hook_stderr": "ask a human"},
    )


# --- start: the call -----------------------------------------------------------------------------


def test_a_pending_start_is_gated_with_a_dry_run_that_runs_the_hooks(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out = env.start(capsys, f"main:{KEY}", "--decision-id=d-1")
    assert code == 13 and out["pending"]["escalated_by"] is None
    (call,) = prechecks(env)
    argv = list(call.argv)
    assert argv[:2] == ["transition", KEY] or KEY in argv
    for wanted in ("--dry-run", "--run-hooks", "--json", "--decision-id=d-1"):
        assert wanted in argv
    for never in ("--yes", "--override-escalation"):
        assert never not in argv
    assert not any(a.startswith("--expect-plan") for a in argv)
    plan = [c for c in env.calls("ticketctl", "transition") if "--dry-run" in c.argv][0]
    assert plan.argv != call.argv and "--run-hooks" not in plan.argv  # the plan is made first
    assert real_writes(env) == []


def test_a_precheck_that_passes_leaves_the_dialog_to_the_person(
    env: StartEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with person([b"y\n"]) as who:
        at_terminal(monkeypatch, who)
        code, out = env.start(capsys, f"main:{KEY}")
        assert code == 0 and out["work"]["phase"] == "starting"
        assert who.prompts == 1
    assert len(prechecks(env)) == 1 and len(real_writes(env)) == 1  # advisory: the write re-runs


def test_the_precheck_runs_before_the_dialog_not_after(
    env: StartEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[int] = []
    with person([b"n\n"]) as who:
        at_terminal(monkeypatch, who)
        original = who.text

        def text() -> str:
            seen.append(len(prechecks(env)))
            return original()

        who.text = text  # type: ignore[method-assign]
        code, _ = env.start(capsys, f"main:{KEY}")
        who.text()
    assert code == 20 and seen == [1]  # the call was made before anything was asked


# --- start: a veto -------------------------------------------------------------------------------


def test_a_veto_is_exit_11_and_no_question_is_asked(
    env: StartEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    veto(env, "freeze until Monday", decision_ids=["gate-1"])
    with person([b"y\n"]) as who:
        at_terminal(monkeypatch, who)
        code, out = env.start(capsys, f"main:{KEY}")
        assert who.prompts == 0 and who.text() == ""
    err = error_of(out)
    assert code == 11 and err["code"] == "hook_vetoed" and err["tool"] == "ticketctl"
    assert err["hook"] == "pre-transition" and err["hook_stderr"] == "freeze until Monday"
    assert err["decision_ids"] == ["gate-1"]
    assert real_writes(env) == [] and env.row() is None and env.pending() == []
    (rel,) = released(env)
    assert "--failed" not in rel  # a human start: a plain release (Claim release rules)


def test_a_veto_reason_is_untrusted_text_cut_and_cleaned(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    hostile = "\x1b[31mred\x1b[0m\x07‮" + "x" * 9000
    veto(env, hostile, validate=False)  # a hostile ticketctl: the schema would refuse it
    code, out = env.start(capsys, f"main:{KEY}")
    shown = error_of(out)["hook_stderr"]
    assert code == 11
    assert "\x1b" not in shown and "\x07" not in shown and "‮" not in shown
    assert len(shown) == 4096 and shown.endswith("<truncated>")
    assert shown.startswith("<U+001B>[31mred<U+001B>[0m<U+0007><U+202E>")


def test_a_veto_without_a_usable_hook_name_has_none(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    veto(env, "no", validate=False, hook="rm -rf /")
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 11 and error_of(out)["hook"] is None


def test_a_veto_of_a_start_auto_run_is_a_refusal_and_the_run_goes_on(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path, started=ASK)
    env.prime(key="DEMO-1")
    veto(env, "frozen")
    claims(env, "DEMO-1", then_empty=True)
    code, out = run_auto(env, capsys)
    assert code == 22 and out["reason"] == "scan_exhausted"
    assert out["refused"] == [{"key": "DEMO-1", "reason": None}] or [
        r["key"] for r in out["refused"]
    ] == ["DEMO-1"]
    (rel,) = released(env)
    assert "--failed" in rel  # skipped with its reason in the claim audit; no retry of the key
    assert len(prechecks(env)) == 1 and real_writes(env) == []
    assert env.pending() == []
    assert any(a["action"] == "claim_release" and a["result"] == "ok" for a in env.audit())


# --- start: an escalation ------------------------------------------------------------------------


def test_an_escalation_records_a_pending_start_and_asks_nobody(
    env: StartEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    escalate(env)
    with person([b"y\n"]) as who:
        at_terminal(monkeypatch, who)
        code, out = env.start(capsys, f"main:{KEY}")
        assert who.prompts == 0
    assert code == 13 and out["pending"]["escalated_by"] == "ticketctl"
    row = env.row()
    assert row is not None and row["phase"] == "pending" and row["cleanup_claim"] == "held"
    assert [p["status"] for p in env.pending()] == ["open"]
    assert released(env) == [] and real_writes(env) == []


def test_ticket_works_own_veto_comes_first_and_the_precheck_is_not_run(
    env: StartEnv, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    hook(env, "pre-transition", script(tmp_path, "no.sh", "exit 1"))
    veto(env, "never reached")
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 11 and error_of(out)["hook"] == "pre-transition"
    assert error_of(out)["hook_stderr"] != "never reached" and prechecks(env) == []


def test_ticket_works_own_escalation_is_not_gated_again(
    env: StartEnv, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    hook(env, "pre-enqueue", script(tmp_path, "up.sh", "exit 13"))
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 13 and out["pending"]["escalated_by"] == "pre-enqueue"
    assert prechecks(env) == []


# --- start: fail closed --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("exit_code", "error_code", "expect_exit"),
    [
        (13, "confirmation_required", 12),  # an exit 13 that is not an escalation
        (12, "provider_error", 12),
        (20, "stale_ticket", 20),
        (22, "invalid_value", 12),
    ],
)
def test_any_other_answer_fails_closed_before_the_question(
    env: StartEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    exit_code: int,
    error_code: str,
    expect_exit: int,
) -> None:
    env.fakes.fail_error(
        "ticketctl",
        exit_code,
        error_code,
        "injected",
        "transition",
        argv_has=("--run-hooks",),
        first=True,
        validate=False,
    )
    with person([b"y\n"]) as who:
        at_terminal(monkeypatch, who)
        code, out = env.start(capsys, f"main:{KEY}")
        assert who.prompts == 0
    assert code == expect_exit and "error" in out
    assert real_writes(env) == [] and env.pending() == [] and env.row() is None


def test_a_crashing_precheck_without_an_envelope_fails_closed(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fakes.fail_exit(
        "ticketctl", 13, "transition", argv_has=("--run-hooks",), first=True, stdout="garbage"
    )
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 12 and error_of(out)["code"] == "lower_failed"
    assert real_writes(env) == [] and env.pending() == []


def test_a_precheck_that_prints_another_plan_fails_closed(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fakes.respond(
        "ticketctl",
        "transition",
        payload=plan_doc("transition", TRANSITION_STEPS, SHA_T2),
        argv_has=("--run-hooks",),
        first=True,
    )
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 20 and error_of(out)["reason"] == "stale_ticket"
    assert real_writes(env) == [] and env.pending() == []


def test_a_ticketctl_without_the_flag_is_tool_too_old(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fakes.fail_error(
        "ticketctl",
        2,
        "usage",
        "unrecognized arguments: --run-hooks",
        "transition",
        argv_has=("--run-hooks",),
        first=True,
        reason="invalid_argument",
        validate=False,
    )
    code, out = env.start(capsys, f"main:{KEY}")
    err = error_of(out)
    assert code == 12 and err["code"] == "tool_too_old" and err["tool"] == "ticketctl"
    assert err["details"]["minimum"] == "0.39.0"
    assert real_writes(env) == [] and env.pending() == []


@pytest.mark.parametrize(
    ("reason", "message"),
    [
        ("invalid_argument", "invalid actor"),
        ("invalid_argument", "invalid decision id"),
        ("invalid_combination", "--run-hooks is not supported for a batch"),
    ],
)
def test_any_other_usage_error_is_lower_failed_without_upgrade_advice(
    env: StartEnv, capsys: pytest.CaptureFixture[str], reason: str, message: str
) -> None:
    env.fakes.fail_error(
        "ticketctl",
        2,
        "usage",
        message,
        "transition",
        argv_has=("--run-hooks",),
        first=True,
        reason=reason,
        validate=False,
    )
    code, out = env.start(capsys, f"main:{KEY}")
    err = error_of(out)
    assert code == 12 and err["code"] == "lower_failed" and err["tool"] == "ticketctl"
    assert err["lower_code"] == "usage" and err["reason"] == reason
    assert "minimum" not in err["details"] and "upgrade" not in err["message"]
    assert real_writes(env) == [] and env.pending() == []


def test_an_invalid_config_exit_2_is_lower_failed_without_upgrade_advice(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fakes.fail_error(
        "ticketctl",
        2,
        "invalid_config",
        "malformed hook config",
        "transition",
        argv_has=("--run-hooks",),
        first=True,
        validate=False,
    )
    code, out = env.start(capsys, f"main:{KEY}")
    err = error_of(out)
    assert code == 12 and err["code"] == "lower_failed" and err["lower_code"] == "invalid_config"
    assert "minimum" not in err["details"]


def test_exit_1_is_an_unrecognized_gate_outcome(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fakes.fail_error(
        "ticketctl",
        1,
        "internal",
        "injected",
        "transition",
        argv_has=("--run-hooks",),
        first=True,
        validate=False,
    )
    code, out = env.start(capsys, f"main:{KEY}")
    err = error_of(out)
    assert code == 12 and err["code"] == "lower_failed"
    assert err["details"]["cause"] == "unrecognized_gate_outcome"
    assert err["details"]["lower_exit"] == 1
    assert real_writes(env) == [] and env.pending() == []


def test_a_missing_ticketctl_is_a_transient_gate_failure(tmp_path: Path) -> None:
    from ticket_work import beforeconfirm
    from ticket_work.gateway import Gateway

    empty = tmp_path / "empty-bin"
    empty.mkdir()
    gw = Gateway(env={"PATH": str(empty)})

    class _Plan:
        sha256 = SHA_T

    class _Write:
        args = ("transition", KEY)
        plan = _Plan()

    stop = beforeconfirm.check(gw, [_Write()], actor="human:t", decision_ids=[])
    assert stop is not None and stop.kind == "fail" and stop.exit_code == 12
    assert stop.body["code"] == "tool_missing" and stop.transient is True


# --- start: when no precheck is made -------------------------------------------------------------


def test_yes_from_a_human_makes_no_precheck(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _ = env.start(capsys, f"main:{KEY}", "--yes")
    assert code == 0 and prechecks(env) == [] and len(real_writes(env)) == 1


def test_a_rule_that_is_auto_makes_no_precheck(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path)  # confirm: auto
    env.prime()
    veto(env)
    code, _ = env.start(capsys, f"main:{KEY}")
    assert code == 0 and prechecks(env) == [] and len(real_writes(env)) == 1


def test_an_empty_plan_makes_no_precheck(env: StartEnv, capsys: pytest.CaptureFixture[str]) -> None:
    env.fakes.respond(
        "ticketctl",
        "transition",
        payload=plan_doc("transition", [], SHA_T),
        argv_has=("--dry-run",),
        first=True,
    )
    veto(env)
    code, _ = env.start(capsys, f"main:{KEY}")
    assert code == 0 and prechecks(env) == []


def test_a_dry_run_start_runs_no_hook_and_makes_no_precheck(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    veto(env)
    code, _ = env.start(capsys, f"main:{KEY}", "--dry-run")
    assert code == 0 and prechecks(env) == []


# --- sync: a status-map rule that asks -----------------------------------------------------------

ASK_MERGED = "      pr_merged: {to: Done, from: [In Review], confirm: ask}\n"


def rule_veto(env: StartEnv) -> None:
    env.fakes.fail_error(
        "ticketctl",
        11,
        "vetoed",
        "vetoed (dry run)",
        "transition",
        argv_has=("--run-hooks",),
        first=True,
        details={"hook": "pre-transition", "hook_stderr": "frozen"},
    )


def test_sync_a_rule_that_asks_is_gated_and_a_veto_is_skipped_vetoed(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = rules_env(monkeypatch, fakes, tmp_path, ASK_MERGED)
    seed(env, [PR(1, state="merged")], live="In Review")
    rule_veto(env)
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and writes(env) == []
    assert outcomes(env)["pr_merged"] == ("skipped", "vetoed")
    assert attention(env)["rule_failed"] == {"event": "pr_merged", "reason": "vetoed"}
    assert [r for r in table(env, "pending") if r["action"] == "transition"] == []
    assert len([c for c in env.calls("ticketctl", "transition") if "--run-hooks" in c.argv]) == 1


def test_sync_an_escalation_is_a_pending_record_of_ticketctl(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = rules_env(monkeypatch, fakes, tmp_path, ASK_MERGED)
    seed(env, [PR(1, state="merged")], live="In Review")
    env.fakes.fail_error(
        "ticketctl",
        13,
        "escalated",
        "escalated (dry run)",
        "transition",
        argv_has=("--run-hooks",),
        first=True,
        details={"hook": "pre-transition"},
    )
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and writes(env) == []
    (record,) = [r for r in table(env, "pending") if r["action"] == "transition"]
    assert record["escalated_by"] == "ticketctl" and record["event"] == "pr_merged"


def test_sync_a_rule_that_is_auto_makes_no_precheck(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = rules_env(monkeypatch, fakes, tmp_path)
    seed(env, [PR(1, state="merged")], live="In Review")
    rule_veto(env)
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and outcomes(env)["pr_merged"] == ("applied", None)
    assert [c for c in env.calls("ticketctl", "transition") if "--run-hooks" in c.argv] == []


def test_a_stale_gate_answer_is_never_stored_as_json_of_the_answer(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    """The veto text lives in the error envelope only; the pending table and the audit log never
    hold it."""
    veto(env, "secret reason")
    env.start(capsys, f"main:{KEY}")
    assert "secret reason" not in json.dumps(env.audit())


# --- confirm: the dialog of a pending start ------------------------------------------------------


def test_confirm_with_a_dialog_is_gated_and_a_veto_leaves_the_record_open(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)  # an automated actor: gated once, passes
    assert len(prechecks(env)) == 1
    veto(env, "frozen since the pending start was recorded")
    with person([b"y\n"]) as who:
        result = confirm_api(env, pid, who.path)
        assert who.prompts == 0
    assert isinstance(result, Failure) and result.exit_code == 11
    assert result.body["hook_stderr"] == "frozen since the pending start was recorded"
    assert len(prechecks(env)) == 2 and real_writes(env) == []
    assert [p["status"] for p in env.pending()] == ["open"]
    assert env.row()["phase"] == "pending"  # type: ignore[index]


def test_confirm_with_a_dialog_and_an_escalation_stays_pending_and_exits_13(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    escalate(env)
    with person([b"y\n"]) as who:
        result = confirm_api(env, pid, who.path)
        assert who.prompts == 0
    assert not isinstance(result, Failure) and result.exit_code == 13
    assert real_writes(env) == [] and [p["status"] for p in env.pending()] == ["open"]


def test_confirm_with_yes_makes_no_precheck(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    code, _ = confirm(env, capsys, pid)
    assert code == 0 and len(prechecks(env)) == 1  # the pending start's own, not the confirm's


# --- confirm: rows 5 and 8 ask nobody, so the gate is not run -----------------------------------


def test_confirm_as_an_auto_actor_makes_no_precheck_and_is_human_only(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    veto(env, "frozen")  # would replace human_only if the gate were run
    code, out = run(env, capsys, "confirm", pid, actor="auto:cron")
    assert code == 2 and error_of(out)["reason"] == "human_only"
    assert len(prechecks(env)) == 1 and real_writes(env) == []
    assert [p["status"] for p in env.pending()] == ["open"]


def test_confirm_without_a_terminal_makes_no_precheck_and_is_human_only(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    veto(env, "frozen")
    code, out = run(env, capsys, "confirm", pid)
    assert code == 2 and error_of(out)["reason"] == "human_only"
    assert len(prechecks(env)) == 1 and real_writes(env) == []
    assert [p["status"] for p in env.pending()] == ["open"]


# --- start: a re-plan after stale_ticket is gated again -----------------------------------------


def stale_then_new_plan(env: StartEnv) -> None:
    """The first real write is stale; the re-plan (3rd dry run) and its gate (4th) see a new
    plan hash."""
    env.fakes.fail_error(
        "ticketctl",
        20,
        "stale_ticket",
        "moved",
        "transition",
        argv_has=("--yes",),
        nth=1,
        first=True,
        reason="stale_ticket",
    )
    env.fakes.respond(
        "ticketctl",
        "transition",
        payload=plan_doc("transition", TRANSITION_STEPS, SHA_T2),
        argv_has=("--dry-run",),
        nth=3,
        first=True,
    )


def test_a_replan_gate_veto_leaves_nothing_landed(
    env: StartEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stale_then_new_plan(env)
    env.fakes.fail_error(
        "ticketctl",
        11,
        "vetoed",
        "a hook vetoed the plan (dry run)",
        "transition",
        argv_has=("--run-hooks",),
        nth=2,
        first=True,
        details={"hook": "pre-transition", "hook_stderr": "frozen meanwhile"},
    )
    with person([b"y\n"]) as who:
        at_terminal(monkeypatch, who)
        code, out = env.start(capsys, f"main:{KEY}")
        assert who.prompts == 1  # only the first dialog
    assert code == 11 and error_of(out)["hook_stderr"] == "frozen meanwhile"
    assert len(prechecks(env)) == 2 and len(real_writes(env)) == 1  # the stale attempt only
    row = env.row()
    assert row is not None and row["phase"] == "failed" and row["restore_state"] == "done"
    assert row["cleanup_claim"] == "released" and json.loads(row["steps"]) == []
    assert len(released(env)) == 1 and env.pending() == []


def test_a_replan_gate_escalation_is_a_pending_record_of_ticketctl(
    env: StartEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stale_then_new_plan(env)
    env.fakes.fail_error(
        "ticketctl",
        13,
        "escalated",
        "a hook escalated the plan (dry run)",
        "transition",
        argv_has=("--run-hooks",),
        nth=2,
        first=True,
        details={"hook": "pre-transition"},
    )
    with person([b"y\n"]) as who:
        at_terminal(monkeypatch, who)
        code, out = env.start(capsys, f"main:{KEY}")
        assert who.prompts == 1
    assert code == 13 and out["pending"]["escalated_by"] == "ticketctl"
    (record,) = env.pending()
    assert record["status"] == "open" and record["escalated_by"] == "ticketctl"
    assert len(real_writes(env)) == 1  # the stale attempt only


# --- start: two writes, the second one is vetoed ------------------------------------------------


ASK_SPRINT = "{to: In Progress, from: [To Do], assign: me, sprint: 7, confirm: ask}"


def test_a_veto_of_the_second_write_stops_the_start_before_any_write(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path, started=ASK_SPRINT)
    env.prime(sprint=True)
    fakes.fail_error(
        "ticketctl",
        11,
        "vetoed",
        "a hook vetoed the plan (dry run)",
        "sprint add",
        argv_has=("--run-hooks",),
        first=True,
        details={"hook": "pre-transition", "hook_stderr": "no sprint changes"},
    )
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 11 and error_of(out)["hook_stderr"] == "no sprint changes"
    assert len(prechecks(env)) == 1  # the transition's, which passed
    assert len(env.calls("ticketctl", "sprint", "add")) == 2  # the plan and the gate call
    assert (
        real_writes(env) == []
        and env.calls("ticketctl", "sprint", "add")[-1].argv.count("--yes") == 0
    )
    assert env.row() is None and env.pending() == []
    assert len(released(env)) == 1
