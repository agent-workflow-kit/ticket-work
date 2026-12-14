"""The start order: hooks, the confirmation, the apply outcomes, the enqueue and the seams."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.fakes import FakeTools
from tests.helpers import assert_golden, validate_against
from tests.startfix import (
    KEY,
    SHA_T,
    SHA_T2,
    SPRINT_STEPS,
    TRANSITION_STEPS,
    WORK_ID,
    StartEnv,
    add_answer,
    golden,
    install_outbox_spy,
    job_for,
    make_env,
    normalized,
    plan_doc,
    result_doc,
    ticket_doc,
)
from tests.storefix import add_item
from ticket_work import start as start_module
from ticket_work.startseams import (
    BasicConfirmation,
    ConfirmRequest,
    DeferredRestore,
    RestoreRequest,
    RestoreResult,
    Verdict,
)

SPRINT_STARTED = "{to: In Progress, from: [To Do], assign: me, sprint: 7, confirm: auto}"
ASK_STARTED = "{to: In Progress, from: [To Do], assign: me, confirm: ask}"


ENQUEUED: list[tuple[str, dict[str, Any]]] = []


@pytest.fixture(autouse=True)
def spy_outbox(monkeypatch: pytest.MonkeyPatch) -> None:
    ENQUEUED.clear()
    install_outbox_spy(monkeypatch, ENQUEUED)


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    return make_env(monkeypatch, fakes, tmp_path)


def sprint_env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    env = make_env(monkeypatch, fakes, tmp_path, started=SPRINT_STARTED)
    env.prime(sprint=True)
    return env


def error_of(out: dict[str, Any]) -> dict[str, Any]:
    return out["error"]


def released(env: StartEnv) -> list[tuple[str, ...]]:
    return [c.argv[1:] for c in env.calls("ticket-queue", "release")]


def script(tmp_path: Path, name: str, body: str) -> str:
    path = tmp_path / name
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return str(path)


def hook(env: StartEnv, name: str, cmd: str) -> None:
    env.extra_args += ["--hook", f"{name}={cmd}"]


class Recorder:
    """A restorer or runner that records what it was asked."""

    def __init__(self, state: str = "deferred") -> None:
        self.requests: list[RestoreRequest] = []
        self.state = state

    def restore(self, request: RestoreRequest) -> RestoreResult:
        self.requests.append(request)
        return RestoreResult(self.state)


# --- hooks (step 7) -----------------------------------------------------------------------------


def test_a_pre_enqueue_veto_exits_11_and_releases_plainly(
    env: StartEnv, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    env.prime()
    hook(env, "pre-enqueue", script(tmp_path, "veto.sh", "echo 'not on fridays' >&2; exit 1"))
    code, out = env.start(capsys, f"main:{KEY}")
    golden("hook_vetoed", out)
    assert code == 11 and error_of(out)["code"] == "hook_vetoed"
    assert error_of(out)["hook"] == "pre-enqueue" and "fridays" in error_of(out)["hook_stderr"]
    assert len(released(env)) == 1 and "--failed" not in released(env)[0]
    assert env.calls("ticketctl", "transition")[-1].argv.count("--yes") == 0
    assert env.row() is None


def test_a_pre_transition_veto_exits_11(
    env: StartEnv, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    env.prime()
    hook(env, "pre-transition", script(tmp_path, "veto.sh", "exit 7"))
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 11 and error_of(out)["hook"] == "pre-transition"
    assert env.row() is None and len(released(env)) == 1


def test_a_veto_wins_over_an_escalation(
    env: StartEnv, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    env.prime()
    hook(env, "pre-enqueue", script(tmp_path, "esc.sh", "exit 13"))
    hook(env, "pre-transition", script(tmp_path, "veto.sh", "exit 1"))
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 11 and error_of(out)["hook"] == "pre-transition"


def test_a_hook_escalation_records_a_pending_start(
    env: StartEnv, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    env.prime()
    hook(env, "pre-enqueue", script(tmp_path, "esc.sh", "exit 13"))
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 13 and out["pending"] is not None and out["work"]["phase"] == "pending"
    record = out["pending"]
    assert record["action"] == "start" and record["escalated_by"] == "pre-enqueue"
    assert record["event"] == "started" and record["rule"] == "started"
    assert record["actor"] == "human:t" and record["status"] == "open"
    assert record["expires"] == "2026-12-08T12:00:00Z"  # pending.start_expiry: 24h
    assert record["plan_sha256"] == {"transition": SHA_T}
    assert len(record["launch_sha256"]) == 64
    assert key_free(record["summary"])
    assert out["applied"] == [] and out["job"] is None
    d = record["details"]
    assert d["unattended"] is False and d["overrides"] == {}
    assert d["previous"] == {"status": "To Do", "sprint_ids": []}
    assert d["intent"] == {"assign": True, "sprint_id": None}
    assert d["changes"][0] == {
        "step": "transition",
        "field": "status",
        "from": "To Do",
        "to": "In Progress",
    }
    assert set(d["plans"]) == {"transition"} and "changes" not in d["plans"]["transition"]
    assert_golden("start/pending.json", normalized(out))
    row = env.row()
    assert row is not None and row["phase"] == "pending" and row["cleanup_claim"] == "held"
    assert row["steps"] == "[]" and row["started_status"] is None and row["run_token"] is None
    assert env.calls("ticketctl", "transition")[-1].argv.count("--yes") == 0
    assert released(env) == []  # the claim stays held
    hooks = [h for h, _ in env.outbox()]
    assert hooks == ["post-pending"] or hooks == []  # delivered after the result
    assert json.loads(env.pending()[0]["details"])["intent"]["assign"] is True


def key_free(summary: str) -> bool:
    return "login" not in summary  # the title never reaches a pending summary


def test_hook_payloads_fit_their_schemas_and_hold_no_ticket_text(
    env: StartEnv, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    env.prime()
    sink = tmp_path / "payloads"
    sink.mkdir()
    cmd = f"/bin/cat > {sink}/$TICKET_WORK_HOOK.json"
    hook(env, "pre-enqueue", cmd)
    hook(env, "pre-transition", cmd)
    code, _ = env.start(capsys, f"main:{KEY}")
    assert code == 0
    enqueue = json.loads((sink / "pre-enqueue.json").read_text(encoding="utf-8"))
    transition = json.loads((sink / "pre-transition.json").read_text(encoding="utf-8"))
    validate_against("hooks/pre-enqueue.json", enqueue)
    validate_against("hooks/pre-transition.json", transition)
    assert enqueue["phase"] is None and enqueue["object_id"] == WORK_ID
    assert transition["event"] == "started" and transition["rule"] == "started"
    assert "changes" not in transition["plan"] and transition["plan"]["plan_sha256"] == SHA_T
    assert "login" not in json.dumps([enqueue, transition])


def test_a_pre_enqueue_phase_is_the_phase_of_an_existing_item(
    env: StartEnv, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    add_item(env.store, WORK_ID, phase="failed", cleanup_claim="released")
    env.prime()
    sink = tmp_path / "p.json"
    hook(env, "pre-enqueue", f"/bin/cat > {sink}")
    env.start(capsys, f"main:{KEY}")
    assert json.loads(sink.read_text(encoding="utf-8"))["phase"] == "failed"


def test_hook_decision_ids_reach_the_audit_of_the_write(
    env: StartEnv, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    env.prime()
    hook(env, "pre-enqueue", script(tmp_path, "d.sh", 'echo \'{"decision_id": "d-77"}\''))
    code, _ = env.start(capsys, f"main:{KEY}")
    assert code == 0
    write = [r for r in env.audit() if r["action"] == "transition"][0]
    row = env.row()
    assert row is not None and json.loads(row["settings"])["decision_ids"] == ["d-77"]
    assert write["decision_id"] == ["d-77"]
    assert "--decision-id=d-77" in env.calls("ticketctl", "transition")[-1].argv


# --- the confirmation (step 8) ------------------------------------------------------------------


def ask_env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    env = make_env(monkeypatch, fakes, tmp_path, started=ASK_STARTED)
    env.prime()
    return env


def test_a_rule_that_asks_makes_a_non_tty_human_start_pending(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path)
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 13 and out["pending"]["escalated_by"] is None
    assert env.row() is not None and env.row()["phase"] == "pending"  # type: ignore[index]
    hooks = [p["status"] for p in env.pending()]
    assert hooks == ["open"]


def test_yes_from_a_human_applies_a_rule_that_asks(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path)
    code, out = env.start(capsys, "--yes", f"main:{KEY}")
    assert code == 0 and out["work"]["phase"] == "starting"


def test_an_automated_actor_gets_a_pending_start_for_a_rule_that_asks(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path)
    code, out = env.start(capsys, f"main:{KEY}", actor="auto:cron")
    assert code == 13
    assert (
        out["pending"]["details"]["unattended"] is True and out["pending"]["actor"] == "auto:cron"
    )


def test_an_enforced_gate_hook_applies_a_rule_that_asks(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path)
    gate = script(tmp_path, "gate.sh", 'echo \'{"enforced": true, "decision": "allow"}\'')
    hook(env, "pre-transition", gate)
    code, out = env.start(capsys, f"main:{KEY}", actor="auto:cron")
    assert code == 0 and out["work"]["phase"] == "starting"


def test_a_hook_that_exits_zero_without_the_signal_is_no_gate(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path)
    hook(env, "pre-transition", script(tmp_path, "plain.sh", "exit 0"))
    code, _ = env.start(capsys, f"main:{KEY}", actor="auto:cron")
    assert code == 13


def test_a_declined_dialog_stores_nothing_and_releases_plainly(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path)
    seen: list[ConfirmRequest] = []

    def no(request: ConfirmRequest) -> bool:
        seen.append(request)
        return False

    env.customize(monkeypatch, tty=True, confirmation=BasicConfirmation(dialog=no))
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 20 and error_of(out)["reason"] == "declined"
    assert env.row() is None and len(released(env)) == 1 and "--failed" not in released(env)[0]
    request = seen[0]
    assert request.key == KEY and request.title == "Fix the login page"
    assert request.repo == "host.example/org/repo" and request.branch.startswith("feat/DEMO-2")
    assert request.reporter_account_id == "acct-0001" and request.reporter_trusted is True
    assert request.changes[0]["field"] == "status" and request.queue_full is False
    assert request.mode == "interactive" and request.setting_sources == ["project"]


def test_an_accepted_dialog_applies(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path)
    env.customize(monkeypatch, tty=True, confirmation=BasicConfirmation(dialog=lambda r: True))
    code, _ = env.start(capsys, f"main:{KEY}")
    assert code == 0


@pytest.mark.parametrize(
    ("verdict", "code"), [(Verdict.PENDING, 13), (Verdict.DECLINED, 20), (Verdict.PROCEED, 0)]
)
def test_the_confirmation_seam_decides_the_outcome(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    verdict: Verdict,
    code: int,
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path)

    class Fixed:
        def decide(self, request: ConfirmRequest) -> Verdict:
            return verdict

    env.customize(monkeypatch, confirmation=Fixed())
    got, _ = env.start(capsys, f"main:{KEY}")
    assert got == code


def test_a_pending_start_is_applied_later_by_apply_with_its_record(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The seam #26 (``confirm``) uses: evaluate again, then ``apply`` with the pending id."""
    env = ask_env(monkeypatch, fakes, tmp_path)
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 13
    pending_id = out["pending"]["id"]
    result = env.run_api(start_module.StartRequest(key=f"main:{KEY}", yes=True))
    assert isinstance(result, start_module.Failure) and result.reason == "already_started"
    assert result.details["hint"] == "confirm"
    # what confirm does: evaluate with live data, then continue at step 9
    from ticket_work.config import load_config
    from ticket_work.gateway import Gateway
    from ticket_work.hooks import Hooks
    from ticket_work.leases import Leases
    from ticket_work.store import Store
    from ticket_work.workstore import load_item

    store = Store.open("t")
    try:
        config = load_config(env.cfg)
        gateway = Gateway.from_config(config.data)
        services = start_module.new_services(
            config=config,
            gateway=gateway,
            hooks=Hooks(gateway, config.data, state_dir=env.state_dir),
            actor="human:t",
            tty=False,
            state_dir=env.state_dir,
            store=store,
        )
        item = load_item(store.conn, WORK_ID)
        run = start_module.Start(services, start_module.StartRequest(key=f"main:{KEY}", yes=True))
        run.lease = Leases(store).acquire("ticket", WORK_ID, timeout=1)
        claim = json.loads(item["claim"])  # type: ignore[index]
        cand = start_module.Candidate("main", KEY, WORK_ID, {**claim}, True, item, False)
        prep = run.evaluate(cand)
        done = run.apply(prep, cand, pending_id=pending_id)
        assert done.exit_code == 0 and done.data["work"]["phase"] == "starting"
        done.after_print()
    finally:
        store.close()
    assert [p["status"] for p in env.pending()] == ["confirmed"]
    assert env.pending()[0]["resolved"] == "2026-12-07T12:00:00Z"


# --- --auto: the gate and the release decisions (API; the scan loop is #28) -----------------


def auto_request(**kw: Any) -> start_module.StartRequest:
    return start_module.StartRequest(auto=True, **kw)


def capacity_payload(free: int | None) -> dict[str, Any]:
    queue = {
        "queue": "tickets",
        "known": True,
        "cap": None if free is None else 2,
        "running": 0,
        "queued": 0,
        "free": free,
        "effective_free": free,
    }
    return {"queues": [queue], "global": {"cap": None, "running": 0, "queued": 0, "free": None}}


def test_the_gate_reports_no_capacity(env: StartEnv) -> None:
    env.fakes.respond("jobsctl", "capacity", payload=capacity_payload(0))
    result = env.run_api(auto_request(), actor="auto:cron")
    assert result.exit_code == 22 and result.data == {
        "nothing_to_start": True,
        "reason": "no_capacity",
    }
    assert env.calls("ticket-queue", "next") == []


def test_the_gate_counts_open_pending_starts_against_the_capacity(env: StartEnv) -> None:
    add_item(env.store, "main:OLD-1", phase="pending")
    env.store.conn.execute(
        "INSERT INTO pending(id, work_id, action, status, details, created, expires, actor) "
        "VALUES ('pd-aaaaaaaa', 'main:OLD-1', 'start', 'open', '{}', 'x', 'y', 'auto:cron')"
    )
    env.fakes.respond("jobsctl", "capacity", payload=capacity_payload(1))
    result = env.run_api(auto_request(), actor="auto:cron")
    assert result.exit_code == 22 and result.data["reason"] == "no_capacity"


def test_the_gate_reports_a_pending_start_that_already_exists(env: StartEnv) -> None:
    add_item(env.store, "main:OLD-1", phase="pending")
    env.store.conn.execute(
        "INSERT INTO pending(id, work_id, action, status, details, created, expires, actor) "
        "VALUES ('pd-aaaaaaaa', 'main:OLD-1', 'start', 'open', '{}', 'x', 'y', 'auto:cron')"
    )
    env.fakes.respond("jobsctl", "capacity", payload=capacity_payload(None))
    result = env.run_api(auto_request(), actor="auto:cron")
    assert result.exit_code == 22 and result.data["reason"] == "pending_exists"


def test_an_auto_start_without_jobs_is_refused(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path, extra="jobs:\n  enabled: false\n")
    result = env.run_api(auto_request(), actor="auto:cron")
    assert isinstance(result, start_module.Failure) and result.reason == "invalid_combination"


def test_an_auto_start_releases_a_permanent_refusal_with_failed(env: StartEnv) -> None:
    env.prime(ticket=ticket_stranger())
    env.next_claims()
    env.fakes.respond("jobsctl", "capacity", payload=capacity_payload(None))
    result = env.run_api(auto_request(), actor="auto:cron")
    assert isinstance(result, start_module.Failure) and result.reason == "untrusted_reporter"
    assert released(env)[0].count("--failed") == 1
    assert result.decision is not None
    assert result.decision.refused_key is True and result.decision.run_ends is False


def ticket_stranger() -> dict[str, Any]:
    return ticket_doc(reporter={"account_id": "acct-evil", "display_name": "M"})


def test_an_auto_start_releases_a_transient_failure_plainly_and_ends_the_run(
    env: StartEnv,
) -> None:
    env.prime()
    env.next_claims()
    env.fakes.respond("jobsctl", "capacity", payload=capacity_payload(None))
    env.fakes.fail_error(
        "ticketctl", 12, "rate_limited", "slow down", "get", first=True, retryable=True
    )
    result = env.run_api(auto_request(), actor="auto:cron")
    assert isinstance(result, start_module.Failure) and result.exit_code == 12
    assert "--failed" not in released(env)[0]
    assert result.decision is not None and result.decision.run_ends is True


def test_an_auto_start_refuses_a_stopped_item_found_after_the_claim(env: StartEnv) -> None:
    add_item(env.store, WORK_ID, phase="stopped", cleanup_claim="released")
    env.next_claims()
    env.fakes.respond("jobsctl", "capacity", payload=capacity_payload(None))
    result = env.run_api(auto_request(), actor="auto:cron")
    assert isinstance(result, start_module.Failure) and result.reason == "already_started"
    assert len(released(env)) == 1 and "--failed" not in released(env)[0]
    assert result.decision is not None and result.decision.refused_key is True


def test_an_auto_start_restarts_a_failed_item(env: StartEnv) -> None:
    add_item(env.store, WORK_ID, phase="failed", cleanup_claim="released")
    env.prime()
    env.next_claims()
    env.fakes.respond("jobsctl", "capacity", payload=capacity_payload(None))
    result = env.run_api(auto_request(), actor="auto:cron")
    assert result.exit_code == 0 and result.data["work"]["phase"] == "starting"


# --- apply outcomes: the first write ------------------------------------------------------------


def nothing_landed(env: StartEnv) -> None:
    row = env.row()
    assert row is not None
    assert row["phase"] == "failed" and row["restore_state"] == "done"
    assert row["cleanup_claim"] == "released" and json.loads(row["steps"]) == []
    assert len(released(env)) == 1 and "--failed" not in released(env)[0]  # a human: plain
    failed = [payload for hook_name, payload in ENQUEUED if hook_name == "post-start-failed"]
    assert len(failed) == 1 and failed[0]["restore_state"] == "done"
    assert env.calls("jobsctl", "add")[-1].argv.count("--dry-run") == 1  # only the pre-check


def unknown_outcome(fakes: FakeTools, command: str, **kw: Any) -> None:
    fakes.fail_error(
        "ticketctl",
        12,
        "outcome_unknown",
        "the connection dropped",
        command,
        argv_has=("--yes",),
        first=True,
        outcome_unknown=True,
        retryable=True,
        details={"attempt_id": "a" * 26},
        **kw,
    )


def first_write_error(
    env: StartEnv,
    exit_code: int,
    code: str,
    **fields: Any,
) -> None:
    env.fakes.fail_error(
        "ticketctl",
        exit_code,
        code,
        "injected",
        "transition",
        argv_has=("--yes",),
        first=True,
        **fields,
    )


def test_a_stale_ticket_without_a_terminal_leaves_nothing_landed(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime()
    first_write_error(env, 20, "stale_ticket", reason="stale_ticket")
    code, out = env.start(capsys, f"main:{KEY}")
    golden("stale_ticket", out)
    assert code == 20 and error_of(out)["reason"] == "stale_ticket"
    nothing_landed(env)
    records = [r for r in env.audit() if r["action"] == "transition"]
    assert [r["result"] for r in records] == ["attempted", "failed"]
    assert records[1]["changed"] is False and records[1]["reason"] == "stale_ticket"


def test_a_nothing_landed_item_is_restartable_at_once(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime()
    first_write_error(env, 20, "precondition_failed", reason="precondition_failed")
    code, _ = env.start(capsys, f"main:{KEY}")
    assert code == 20
    env.fakes.respond(
        "ticketctl", "transition", payload=result_doc("transition"), argv_has=("--yes",), first=True
    )
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 0 and out["work"]["phase"] == "starting"
    row = env.row()
    assert row is not None and row["restore_state"] == "none" and row["cleanup_claim"] == "held"


def test_a_human_at_a_terminal_is_asked_again_after_a_stale_ticket(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path, started=ASK_STARTED)
    env.prime()
    asked: list[ConfirmRequest] = []

    def yes(request: ConfirmRequest) -> bool:
        asked.append(request)
        return True

    env.customize(monkeypatch, tty=True, confirmation=BasicConfirmation(dialog=yes))
    fakes.fail_error(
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
    # the re-plan finds a new plan hash (the 2nd dry run is the before-confirm check of the first)
    for nth in (3, 4):
        fakes.respond(
            "ticketctl",
            "transition",
            payload=plan_doc("transition", TRANSITION_STEPS, SHA_T2),
            argv_has=("--dry-run",),
            nth=nth,
            first=True,
        )
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 0, out
    assert len(asked) == 2
    writes = [c for c in env.calls("ticketctl", "transition") if "--yes" in c.argv]
    assert [
        f"--expect-plan={SHA_T}" in writes[0].argv,
        f"--expect-plan={SHA_T2}" in writes[1].argv,
    ] == [
        True,
        True,
    ]
    row = env.row()
    assert row is not None and json.loads(row["plan_sha256"]) == {"transition": SHA_T2}


def test_a_second_stale_ticket_leaves_nothing_landed(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path)
    env.prime()
    env.customize(monkeypatch, tty=True)
    first_write_error(env, 20, "stale_ticket", reason="stale_ticket")
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 20 and error_of(out)["reason"] == "stale_ticket"
    assert len([c for c in env.calls("ticketctl", "get")]) == 2  # one re-plan
    nothing_landed(env)


def test_a_pre_transition_hook_runs_again_only_when_the_plan_hash_changed(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path)
    env.prime()
    counter = tmp_path / "runs"
    hook(env, "pre-transition", f"echo x >> {counter}")
    env.customize(monkeypatch, tty=True)
    fakes.fail_error(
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
    code, _ = env.start(capsys, f"main:{KEY}")
    assert code == 0
    assert counter.read_text(encoding="utf-8").count("x") == 1  # same hash: no second run


@pytest.mark.parametrize(
    ("exit_code", "code", "fields", "expect_exit", "reason"),
    [
        (20, "precondition_failed", {"reason": "precondition_failed"}, 20, "precondition_failed"),
        (20, "no_such_transition", {"reason": "no_such_transition"}, 20, "no_such_transition"),
        (20, "sprint_closed", {"reason": "sprint_closed"}, 20, "sprint_closed"),
        (12, "rejected", {}, 12, None),
        (12, "lookup_incomplete", {}, 12, None),
        (12, "rate_limited", {"retryable": True}, 12, None),
        (22, "invalid_request", {"reason": "invalid_value"}, 12, None),
    ],
)
def test_a_first_write_that_cannot_land_leaves_nothing_landed(
    env: StartEnv,
    capsys: pytest.CaptureFixture[str],
    exit_code: int,
    code: str,
    fields: dict[str, Any],
    expect_exit: int,
    reason: str | None,
) -> None:
    env.prime()
    first_write_error(env, exit_code, code, **fields)
    got, out = env.start(capsys, f"main:{KEY}")
    assert got == expect_exit, out
    if reason is not None:
        assert error_of(out)["reason"] == reason
    nothing_landed(env)


def test_ticketctls_own_veto_exits_11_with_nothing_landed(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime()
    first_write_error(env, 11, "vetoed", details={"hook": "pre-transition", "hook_stderr": "no"})
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 11 and error_of(out)["code"] == "hook_vetoed"
    nothing_landed(env)


def test_ticketctls_own_escalation_returns_the_item_to_pending(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime()
    env.fakes.fail_exit(
        "ticketctl",
        13,
        "transition",
        argv_has=("--yes",),
        first=True,
        stdout=json.dumps({"error": escalation_body()}),
    )
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 13 and out["pending"]["escalated_by"] == "ticketctl"
    row = env.row()
    assert row is not None and row["phase"] == "pending" and row["cleanup_claim"] == "held"
    assert row["steps"] == "[]" and row["started_status"] is None
    assert [p["status"] for p in env.pending()] == ["open"]
    assert released(env) == []
    assert env.audit()[-1]["action"] == "transition" and env.audit()[-1]["result"] == "failed"


def escalation_body() -> dict[str, Any]:
    return {
        "code": "escalated",
        "message": "a hook escalated",
        "reason": None,
        "retryable": False,
        "retry_after_s": None,
        "outcome_unknown": False,
        "site": None,
        "key": None,
        "details": {},
    }


def test_an_unknown_outcome_is_rerun_once_with_the_same_plan(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime()
    unknown_outcome(env.fakes, "transition", nth=1)
    env.fakes.respond(
        "ticketctl",
        "transition",
        payload=result_doc("transition", result="unchanged"),
        argv_has=("--yes",),
        nth=2,
        first=True,
    )
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 0, out
    writes = [c for c in env.calls("ticketctl", "transition") if "--yes" in c.argv]
    assert len(writes) == 2 and writes[0].argv == writes[1].argv
    # the retry answered unchanged: the first request is what landed, so the write is ours
    assert [a["status"] for a in out["applied"]] == ["applied", "applied"]
    row = env.row()
    assert row is not None and row["started_status"] == "In Progress"
    assert row["last_written_status"] == "In Progress"
    assert json.loads(row["intent"]) == {"assign": True, "sprint_id": None}
    records = [r for r in env.audit() if r["action"] == "transition"]
    assert [r["result"] for r in records] == ["attempted", "unknown", "attempted", "ok"]
    assert [r["changed"] for r in records] == [None, None, None, False]


def test_an_unknown_outcome_twice_runs_the_restore_flow_and_exits_12(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    env.prime()
    restorer = Recorder("done")
    env.customize(monkeypatch, restorer=restorer)
    unknown_outcome(env.fakes, "transition")
    code, out = env.start(capsys, f"main:{KEY}")
    golden("restore_done", out)
    assert code == 12 and error_of(out)["details"]["restore"] == "done"
    request = restorer.requests[0]
    assert request.cause == "outcome_unknown" and request.work_id == WORK_ID
    assert request.release.value == "plain" and request.actor == "human:t"  # retryable
    row = env.row()
    assert row is not None and row["phase"] == "applying" and row["cleanup_claim"] == "held"
    assert json.loads(row["steps"])[-1]["status"] == "unknown"
    assert row["started_status"] == "In Progress" and json.loads(row["intent"])["assign"] is True
    assert released(env) == []  # the restore flow releases


def test_the_deferred_restorer_leaves_the_item_for_the_repair_step(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The seam's safe default (a ``Services`` built by hand); ``new_services`` installs the
    real restorer (``test_restore.py``)."""
    env.prime()
    env.customize(monkeypatch, restorer=DeferredRestore())
    unknown_outcome(env.fakes, "transition")
    code, out = env.start(capsys, f"main:{KEY}")
    golden("restore_deferred", out)
    assert code == 12 and error_of(out)["details"]["restore"] == "deferred"
    row = env.row()
    assert row is not None and row["phase"] == "applying" and row["run_token"]
    # the repair step needs: previous, intent, started_status, the claim, the lease to be dead
    assert json.loads(row["previous"])["status"] == "To Do" and row["claim"]
    again, again_out = env.start(capsys, f"main:{KEY}")
    assert again == 20 and error_of(again_out)["details"] == {"phase": "applying", "hint": "sync"}


def test_a_partial_write_runs_the_restore_flow(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    env.prime()
    restorer = Recorder("failed")
    env.customize(monkeypatch, restorer=restorer)
    partial = {
        **result_doc("transition", result="partial"),
        "steps": [
            {"kind": "assign", "status": "done"},
            {"kind": "transition", "status": "failed", "code": "rejected"},
        ],
    }
    first_write_error(env, 12, "partial", details={"result": partial})
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 12 and restorer.requests[0].cause == "partial"
    assert restorer.requests[0].release.value == "failed"
    assert error_of(out)["details"]["restore"] == "failed"
    records = [r for r in env.audit() if r["action"] == "transition"]
    assert [r["result"] for r in records] == ["attempted", "partial"]
    assert records[1]["changed"] is True
    row = env.row()
    assert row is not None
    assert {e["step"]: e["status"] for e in json.loads(row["steps"])} == {
        "assign": "failed",
        "transition": "failed",
    }


# --- apply outcomes: a later write (sprint add) -------------------------------------------------


@pytest.mark.parametrize(
    ("exit_code", "code", "fields", "detail"),
    [
        (20, "sprint_closed", {"reason": "sprint_closed"}, "sprint_closed"),
        (11, "vetoed", {"details": {"hook": "pre-transition", "hook_stderr": "no"}}, "vetoed"),
        (12, "rate_limited", {"retryable": True}, "rate_limited"),
        (20, "stale_ticket", {"reason": "stale_ticket"}, "stale_ticket"),
    ],
)
def test_a_failed_sprint_write_is_a_warning_and_the_start_goes_on(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    exit_code: int,
    code: str,
    fields: dict[str, Any],
    detail: str,
) -> None:
    env = sprint_env(monkeypatch, fakes, tmp_path)
    fakes.fail_error(
        "ticketctl", exit_code, code, "no", "sprint add", argv_has=("--yes",), first=True, **fields
    )
    got, out = env.start(capsys, f"main:{KEY}")
    assert got == 0, out
    assert {"code": "sprint_failed"} == {"code": out["warnings"][0]["code"]}
    assert [a["status"] for a in out["applied"]] == ["applied", "applied", "failed"]
    row = env.row()
    assert row is not None and row["phase"] == "starting" and row["started_status"] == "In Progress"
    attention = json.loads(row["attention"])
    assert [a["reason"] for a in attention] == ["sprint_failed"]
    assert out["job"]["id"] == "jb-aaaaaa22"
    assert attention[0]["detail"]["code"] == detail
    assert [e["status"] for e in json.loads(row["steps"])] == ["applied", "applied", "failed"]


def test_an_escalated_sprint_write_is_sprint_failed_with_detail_escalated(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = sprint_env(monkeypatch, fakes, tmp_path)
    fakes.fail_exit(
        "ticketctl",
        13,
        "sprint add",
        argv_has=("--yes",),
        first=True,
        stdout=json.dumps({"error": escalation_body()}),
    )
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 0
    row = env.row()
    assert row is not None
    assert json.loads(row["attention"])[0]["detail"] == {"code": "escalated"}


def test_a_stale_sprint_write_is_planned_again_once(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = sprint_env(monkeypatch, fakes, tmp_path)
    # the transition landed: the live ticket is in the started status from the second read on
    fakes.respond(
        "ticketctl",
        "get",
        payload=ticket_doc(status="In Progress", assignee="acct-0001"),
        nth=2,
        first=True,
    )
    fakes.fail_error(
        "ticketctl",
        20,
        "stale_ticket",
        "moved",
        "sprint add",
        argv_has=("--yes",),
        nth=1,
        first=True,
        reason="stale_ticket",
    )
    fakes.respond(
        "ticketctl",
        "sprint add",
        payload=plan_doc("sprint_add", SPRINT_STEPS, "e" * 64),
        argv_has=("--dry-run",),
        nth=2,
        first=True,
    )
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 0 and out["warnings"] == []
    sprint_writes = [c for c in env.calls("ticketctl", "sprint", "add") if "--yes" in c.argv]
    assert [f"--expect-plan={'e' * 64}" in w.argv for w in sprint_writes] == [False, True]
    assert len([c for c in env.calls("ticketctl", "transition") if "--yes" in c.argv]) == 1
    row = env.row()
    assert row is not None and row["started_status"] == "In Progress"
    assert json.loads(row["intent"]) == {"assign": True, "sprint_id": 7}  # the re-plan keeps it


def test_an_unknown_sprint_write_is_rerun_then_a_sprint_failure(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = sprint_env(monkeypatch, fakes, tmp_path)
    unknown_outcome(fakes, "sprint add")
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 0 and out["warnings"][0]["code"] == "sprint_failed"
    assert [a["status"] for a in out["applied"]][-1] == "unknown"
    assert len([c for c in env.calls("ticketctl", "sprint", "add") if "--yes" in c.argv]) == 2
    row = env.row()
    assert row is not None
    assert [e["status"] for e in json.loads(row["steps"])] == ["applied", "applied", "unknown"]


# --- the enqueue (step 11) and the job pre-check (step 5) ---------------------------------------


def dry_job_argv(env: StartEnv) -> tuple[str, ...]:
    return [c for c in env.calls("jobsctl", "add") if "--dry-run" in c.argv][0].argv


def test_the_job_flags_are_the_ones_of_the_interface(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime()
    env.start(capsys, f"main:{KEY}")
    real = [c for c in env.calls("jobsctl", "add") if "--dry-run" not in c.argv][0].argv
    text = json.dumps(list(real[1:]), indent=1)
    text = text.replace(str(env.state_dir), "STATE").replace(str(env.tmp_path), "TMP")
    text = text.replace(real[real.index("--") + 1], "PYTHON")
    assert_golden("start/jobsctl_add_argv.json", text + "\n")
    assert real[real.index("--") + 1 :][-2:] == ("_job", WORK_ID)
    assert (env.state_dir / "jobs").is_dir() and (
        (env.state_dir / "jobs").stat().st_mode & 0o777
    ) == 0o700


def expected_add(env: StartEnv) -> tuple[str, ...]:
    """The argv ``jobsctl add`` gets for ``WORK_ID`` in this test process."""
    import os
    import sys

    from ticket_work import jobspec

    spec = jobspec.build_spec(
        work_id=WORK_ID,
        key=KEY,
        queue="tickets",
        state_dir=env.state_dir,
        kill_grace="120s",
        pass_env=[],
        executable=jobspec.executable_argv(sys.argv[0]),
        config_path=env.cfg,
        actor="human:t",
        environ=os.environ,
    )
    return ("add", *spec.add_args()[1:])


def test_an_existing_job_of_ours_in_the_precheck_is_already_started(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime()
    mine = add_answer(job_for(expected_add(env)), created=False, dry_run=True)
    env.fakes.respond("jobsctl", "add", payload=mine, argv_has=("--dry-run",), first=True)
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 20 and error_of(out)["reason"] == "already_started"
    assert error_of(out)["details"]["hint"] == "sync" and env.row() is None
    assert len(released(env)) == 1


def test_a_job_under_the_key_that_is_not_ours_is_job_key_taken(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime()
    foreign = job_for(
        (
            "add",
            "--queue",
            "tickets",
            "--unique-key",
            f"ticket:{WORK_ID}",
            "--cwd",
            "/x",
            "--label",
            "a=1",
            "--",
            "echo",
            "hi",
        )
    )
    env.fakes.respond(
        "jobsctl",
        "add",
        payload=add_answer(foreign, created=False, dry_run=True),
        argv_has=("--dry-run",),
        first=True,
    )
    code, out = env.start(capsys, f"main:{KEY}")
    golden("job_key_taken", out)
    assert code == 20 and error_of(out)["reason"] == "job_key_taken"
    assert error_of(out)["details"] == {"job_id": "jb-existing"}
    assert env.row() is None and len(released(env)) == 1


def test_an_undefined_pass_env_variable_fails_the_start_before_anything_changes(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime()
    answer = add_answer(None, created=False, dry_run=True)
    answer["warnings"] = [{"code": "pass_env_undefined", "message": "undefined", "variable": "TOK"}]
    env.fakes.respond("jobsctl", "add", payload=answer, argv_has=("--dry-run",), first=True)
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 12 and error_of(out)["details"]["cause"] == "pass_env_undefined"
    assert env.row() is None


def test_an_identical_existing_job_is_accepted_with_a_warning(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    """The add of step 11 finds the job a crashed earlier run (or a race) created: identical, so
    it is ours."""
    env.prime()
    existing = add_answer(job_for(expected_add(env)), created=False)
    env.fakes.respond("jobsctl", "add", payload=existing, nth=2, first=True)
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 0, out
    assert out["job"]["id"] == "jb-existing"
    assert out["warnings"] == [
        {"code": "existing_job", "message": "an identical job already existed"}
    ]
    row = env.row()
    assert row is not None and row["phase"] == "starting"


def test_a_job_that_differs_is_job_key_taken_and_restores_after_a_landed_write(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    env.prime()
    restorer = Recorder("done")
    env.customize(monkeypatch, restorer=restorer)
    other = job_for(
        (
            "add",
            "--queue",
            "tickets",
            "--unique-key",
            f"ticket:{WORK_ID}",
            "--cwd",
            "/x",
            "--label",
            "a=1",
            "--",
            "echo",
            "hi",
        )
    )
    # the pre-check sees no job; the real add finds one that appeared since
    env.fakes.respond("jobsctl", "add", payload=add_answer(other, created=False), nth=2, first=True)
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 20 and error_of(out)["reason"] == "job_key_taken"
    assert restorer.requests[0].cause == "job_key_taken"
    row = env.row()
    assert row is not None and row["phase"] == "applying"


def test_a_job_that_differs_with_an_empty_plan_leaves_nothing_landed(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime()
    env.fakes.respond(
        "ticketctl",
        "transition",
        payload=plan_doc("transition", [], "d" * 64),
        argv_has=("--dry-run",),
        first=True,
    )
    other = job_for(
        (
            "add",
            "--queue",
            "tickets",
            "--unique-key",
            f"ticket:{WORK_ID}",
            "--cwd",
            "/x",
            "--label",
            "a=1",
            "--",
            "echo",
            "hi",
        )
    )
    env.fakes.respond("jobsctl", "add", payload=add_answer(other, created=False), nth=2, first=True)
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 20 and error_of(out)["reason"] == "job_key_taken"
    row = env.row()
    assert row is not None and row["phase"] == "failed" and row["restore_state"] == "done"
    assert len(released(env)) == 1


def test_a_failed_add_after_a_landed_write_runs_the_restore_flow(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    env.prime()
    restorer = Recorder("done")
    env.customize(monkeypatch, restorer=restorer)
    env.fakes.fail_error(
        "jobsctl", 12, "internal", "boom", "add", nth=2, first=True
    ) if False else None
    env.fakes.fail_exit(
        "jobsctl",
        12,
        "add",
        nth=2,
        first=True,
        stdout=json.dumps({"error": {"code": "version_skew", "message": "x", "reason": None}}),
    )
    code, _ = env.start(capsys, f"main:{KEY}")
    assert code == 12 and restorer.requests[0].cause == "enqueue_failed"
    enqueue = [r["result"] for r in env.audit() if r["action"] == "enqueue"]
    assert enqueue == ["attempted", "failed"]


def test_a_queue_that_is_full_adds_a_warning(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime()
    env.fakes.respond("jobsctl", "capacity", payload=capacity_payload(0))
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 0 and out["warnings"] == [
        {"code": "queue_full", "message": "the job will wait in the queue"}
    ]


# --- no jobsctl: the foreground path (seam, #30) ---------------------------------------------


def test_without_jobsctl_and_without_a_runner_the_start_refuses_before_any_call(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path, extra="jobs:\n  enabled: false\n")
    env.customize(monkeypatch, foreground=None)  # services built by hand have no runner
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 1 and error_of(out)["reason"] == "not_implemented"
    assert error_of(out)["details"] == {"todo": "#30"}
    assert fakes.calls() == []


def test_a_foreground_start_stores_the_marker_releases_the_lease_and_exits_with_the_job(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path, extra="jobs:\n  enabled: false\n")
    env.prime()
    seen: dict[str, Any] = {}

    class Runner:
        def run(self, work_id: str) -> int:
            from ticket_work.leases import Leases
            from ticket_work.store import Store

            store = Store.open("t")
            try:
                seen["row"] = dict(
                    zip(
                        ["job", "phase"],
                        store.conn.execute(
                            "SELECT job, phase FROM work_items WHERE id = ?", (work_id,)
                        ).fetchone(),
                        strict=True,
                    )
                )
                seen["lease_free"] = Leases(store).info("ticket", work_id) is None
            finally:
                store.close()
            seen["work_id"] = work_id
            return 14

    env.customize(monkeypatch, foreground=Runner())
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 14 and out["job"] == {"id": None, "foreground": True, "exit_code": 14}
    assert seen["work_id"] == WORK_ID and seen["lease_free"] is True
    job = json.loads(seen["row"]["job"])
    assert job["id"] is None and job["foreground"] is True and isinstance(job["pid"], int)
    assert seen["row"]["phase"] == "starting"
    assert env.calls("jobsctl", "add") == []


# --- busy, restart, stored overrides ------------------------------------------------------------


def test_a_held_ticket_lease_is_busy_and_nothing_is_claimed(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from ticket_work.leases import Leases

    monkeypatch.setattr(start_module, "LEASE_WAIT_SECONDS", 0.2)
    lease = Leases(env.store).acquire("ticket", WORK_ID, timeout=1)
    try:
        code, out = env.start(capsys, f"main:{KEY}")
    finally:
        lease.release()
    assert code == 20 and error_of(out)["reason"] == "busy"
    assert env.calls("ticket-queue", "claim") == []


def test_a_restart_resets_the_run_and_keeps_the_agent(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    attention = json.dumps(
        [
            {
                "reason": "restore_failed",
                "detail": {"code": "status_moved"},
                "since": "2026-12-01T00:00:00Z",
            },
            {"reason": "pending_expired", "detail": None, "since": "2026-12-01T00:00:00Z"},
            {"reason": "job_failed", "detail": None, "since": "2026-12-01T00:00:00Z"},
            {"reason": "agent_blocked", "detail": None, "since": "2026-12-01T00:00:00Z"},
        ]
    )
    add_item(
        env.store,
        WORK_ID,
        phase="stopped",
        cleanup_claim="released",
        restore_state="failed",
        run_token="oldtoken",
        agent=json.dumps({"id": "ag-1", "status": "parked", "needs_attention": None}),
        attention=attention,
        requested_keys=json.dumps(["OLD-1"]),
    )
    env.prime()
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 0
    row = env.row()
    assert row is not None and row["run_token"] not in (None, "oldtoken")
    assert row["restore_state"] == "none" and json.loads(row["agent"])["id"] == "ag-1"
    assert [a["reason"] for a in json.loads(row["attention"])] == ["agent_blocked"]
    assert json.loads(row["requested_keys"]) == ["OLD-1"]
    events = env.store.conn.execute("SELECT event FROM events").fetchall()
    assert events == [("started",)]
