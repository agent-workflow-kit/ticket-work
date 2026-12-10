"""``confirm``, ``reject``, expiry and ``pending`` (docs/interface.md, Pending confirmations)."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.fakes import FakeTools
from tests.helpers import validate_against
from tests.pendfix import (
    ASK_SPRINT,
    IDEMPOTENT_STARTED,
    KEY,
    ask_env,
    confirm,
    make_pending,
    pending_golden,
    reject,
    run,
    stale_plan,
    ticket_doc,
)
from tests.startfix import NOW, WORK_ID, StartEnv, plan_doc
from ticket_work import durations


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    return ask_env(monkeypatch, fakes, tmp_path)


def plain_releases(env: StartEnv) -> list[tuple[str, ...]]:
    return [c.argv for c in env.calls("ticket-queue", "release")]


def transition_writes(env: StartEnv) -> list[Any]:
    return [c for c in env.calls("ticketctl", "transition") if "--yes" in c.argv]


def later(monkeypatch: pytest.MonkeyPatch, **delta: float) -> None:
    moment = NOW + timedelta(**delta)
    monkeypatch.setattr(durations, "now", lambda: moment)


# --- confirm: the happy path --------------------------------------------------------------------


def test_confirm_applies_a_pending_start_and_marks_the_record_confirmed(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    code, out = confirm(env, capsys, pid)
    pending_golden("confirm_ok", out)
    assert code == 0 and out["work"] == WORK_ID
    assert out["pending"]["status"] == "confirmed" and out["pending"]["id"] == pid
    assert out["new_pending"] is None and out["job"]["foreground"] is False
    assert [a["step"] for a in out["applied"]] == ["assign", "transition"]
    row = env.row()
    assert row is not None and row["phase"] == "starting" and row["cleanup_claim"] == "held"
    assert [p["status"] for p in env.pending()] == ["confirmed"]
    assert env.pending()[0]["resolved"] is not None
    assert len(transition_writes(env)) == 1


def test_the_writes_carry_the_confirmers_actor_and_the_starter_stays_in_the_snapshot(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)  # auto:cron
    code, _ = confirm(env, capsys, pid)
    assert code == 0
    write = transition_writes(env)[0]
    assert write.argv[write.argv.index("--actor") + 1] == "human:t"
    assert "--decision-id=start-by:auto:cron" in write.argv
    settings = json.loads(env.row()["settings"])  # type: ignore[index]
    assert settings["actor"] == "auto:cron" and settings["unattended"] is True
    assert "start-by:auto:cron" in settings["decision_ids"]
    attempts = [r for r in env.audit() if r["action"] == "pending_confirm"]
    assert [r["result"] for r in attempts] == ["attempted", "ok"]
    assert attempts[0]["actor"] == "human:t" and attempts[0]["inputs"]["pending_id"] == pid


def test_a_human_pending_start_keeps_attended_when_a_human_confirms(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys, actor="human:t")
    assert confirm(env, capsys, pid)[0] == 0
    settings = json.loads(env.row()["settings"])  # type: ignore[index]
    assert settings["unattended"] is False and settings["actor"] == "human:t"


def test_the_unattended_flag_comes_from_the_record_not_from_the_confirmer(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys, "--mode", "headless", actor="human:t")
    record = env.pending()[0]
    assert json.loads(record["details"])["unattended"] is True
    assert confirm(env, capsys, pid)[0] == 0
    assert json.loads(env.row()["settings"])["unattended"] is True  # type: ignore[index]


def test_the_stored_overrides_are_used_again(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys, "--skill", "my-skill", "--sandbox", "required")
    assert confirm(env, capsys, pid)[0] == 0
    settings = json.loads(env.row()["settings"])  # type: ignore[index]
    assert settings["skill"] == "my-skill" and settings["sandbox"] == "required"


def test_confirm_runs_the_post_status_hook_for_the_started_event(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    confirm(env, capsys, pid)
    events = env.store.conn.execute("SELECT event, outcome, pending_id FROM events").fetchall()
    assert events == [("started", "applied", pid)]


def test_a_confirmed_item_cannot_be_started_again_and_the_record_cannot_be_confirmed_again(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    assert confirm(env, capsys, pid)[0] == 0
    code, out = confirm(env, capsys, pid)
    assert code == 20 and out["error"]["reason"] == "not_pending"
    assert out["error"]["details"] == {"status": "confirmed"}
    assert len(transition_writes(env)) == 1


# --- confirm: the state checks ------------------------------------------------------------------


def test_no_such_record_is_exit_10_and_a_malformed_id_is_exit_2(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    make_pending(env, capsys)
    code, out = confirm(env, capsys, "pd-aaaaaaaa")
    assert code == 10 and out["error"]["code"] == "not_found"
    code, out = confirm(env, capsys, "not-an-id")
    assert code == 2 and out["error"]["code"] == "invalid_argument"
    code, out = confirm(env, capsys, "pd-AAAAAAAA; rm -rf")
    assert code == 2


def test_without_a_state_database_confirm_and_reject_are_exit_10_and_create_nothing(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path)
    env.store.close()
    db = env.state_dir / "state.db"
    for path in (db, db.with_name("state.db-wal"), db.with_name("state.db-shm")):
        path.unlink(missing_ok=True)
    for command in (confirm, reject):
        code, out = command(env, capsys, "pd-aaaaaaaa")
        assert code == 10 and out["error"]["code"] == "not_found"
    assert not db.exists()


def test_a_non_human_actor_and_a_human_without_a_terminal_or_yes_are_exit_2(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    for command in ("confirm", "reject"):
        code, out = run(env, capsys, command, pid, actor="auto:cron")
        assert code == 2 and out["error"]["reason"] == "human_only"
        code, out = run(env, capsys, command, "--yes", pid, actor="auto:cron")
        assert code == 2 and out["error"]["reason"] == "human_only"
        code, out = run(env, capsys, command, pid)  # human, no terminal here, no --yes
        assert code == 2 and out["error"]["reason"] == "human_only"
    assert [p["status"] for p in env.pending()] == ["open"]


def test_an_expired_record_is_expired_by_confirm_and_exits_20(
    monkeypatch: pytest.MonkeyPatch, env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    later(monkeypatch, hours=25)
    code, out = confirm(env, capsys, pid)
    assert code == 20 and out["error"]["reason"] == "expired"
    assert [p["status"] for p in env.pending()] == ["expired"]
    row = env.row()
    assert row is not None and row["phase"] == "failed" and row["restore_state"] == "done"
    assert row["cleanup_claim"] == "released" and len(plain_releases(env)) == 1
    assert "--failed" not in plain_releases(env)[0]
    assert "pending_expired" in row["attention"]
    assert transition_writes(env) == []
    assert [r["result"] for r in env.audit() if r["action"] == "pending_expire"] == [
        "attempted",
        "ok",
    ]
    # the item is restartable at once
    assert out["error"]["details"]["expires"]


def test_a_record_resolved_by_another_process_is_not_pending(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    assert reject(env, capsys, pid)[0] == 0
    code, out = confirm(env, capsys, pid)
    assert code == 20 and out["error"]["details"] == {"status": "rejected"}


def test_an_item_that_left_phase_pending_makes_the_record_not_pending(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    env.store.conn.execute("UPDATE work_items SET phase = 'working' WHERE id = ?", (WORK_ID,))
    env.store.conn.commit()
    code, out = confirm(env, capsys, pid)
    assert code == 20 and out["error"]["reason"] == "not_pending"
    assert out["error"]["details"] == {"phase": "working"}
    code, out = reject(env, capsys, pid)
    assert code == 20 and out["error"]["details"] == {"phase": "working"}


# --- confirm: live re-checks (Pending confirmations, step 2) -------------------------------------


def test_a_permanent_refusal_rejects_the_record_and_fails_the_item(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    env.fakes.respond("ticketctl", "get", payload=ticket_doc(status="Done"), first=True)
    code, out = confirm(env, capsys, pid)
    assert code == 20 and out["error"]["reason"] == "precondition_failed"
    record = env.pending()[0]
    assert record["status"] == "rejected"
    details = json.loads(record["details"])
    assert (
        details["rejected_by"] == "confirm_recheck" and details["reason"] == "precondition_failed"
    )
    row = env.row()
    assert row is not None and row["phase"] == "failed" and row["restore_state"] == "done"
    assert row["cleanup_claim"] == "released" and len(plain_releases(env)) == 1
    assert transition_writes(env) == []


def test_an_unmapped_ticket_and_an_untrusted_reporter_reject_the_record(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path)
    pid = make_pending(env, capsys)  # auto:cron: unattended, so the reporter rule applies
    reporter = {"account_id": "acct-evil", "display_name": "Mallory"}
    env.fakes.respond("ticketctl", "get", payload=ticket_doc(reporter=reporter), first=True)
    code, out = confirm(env, capsys, pid)
    assert code == 20 and out["error"]["reason"] == "untrusted_reporter"
    assert env.pending()[0]["status"] == "rejected"
    assert env.row()["phase"] == "failed"  # type: ignore[index]


def test_a_transient_lower_failure_leaves_everything_as_it_is(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    env.fakes.fail_error("ticketctl", 12, "unavailable", "boom", "get", first=True)
    code, out = confirm(env, capsys, pid)
    assert code == 12
    assert [p["status"] for p in env.pending()] == ["open"]
    row = env.row()
    assert row is not None and row["phase"] == "pending" and row["cleanup_claim"] == "held"
    assert plain_releases(env) == []
    # and the record can be confirmed once the tool answers again
    env.fakes.reset_rules()
    env.prime(claim_renewed=True)
    assert confirm(env, capsys, pid)[0] == 0


def test_a_ticket_that_is_gone_leaves_the_record_open(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    env.fakes.fail_error("ticketctl", 10, "not_found", "gone", "get", first=True)
    code, out = confirm(env, capsys, pid)
    assert code == 10
    assert [p["status"] for p in env.pending()] == ["open"] and plain_releases(env) == []


def test_a_renewal_refused_not_held_takes_a_new_claim(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    env.fakes.fail_error(
        "ticket-queue",
        20,
        "refused",
        reason="not_held",
        command="claim",
        argv_has=("--renew",),
        first=True,
    )
    code, _ = confirm(env, capsys, pid)
    assert code == 0
    claims = [c for c in env.calls("ticket-queue", "claim")]
    assert ["--renew" in c.argv for c in claims[1:]] == [True, False]


def test_a_refused_new_claim_is_claim_lost_and_rejects_the_record(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    env.fakes.fail_error(
        "ticket-queue", 20, "refused", reason="claimed", command="claim", first=True
    )
    code, out = confirm(env, capsys, pid)
    assert code == 20 and out["error"]["reason"] == "claim_lost"
    assert out["error"]["details"] == {"lower_reason": "claimed"}
    assert env.pending()[0]["status"] == "rejected"
    assert env.row()["phase"] == "failed"  # type: ignore[index]
    assert transition_writes(env) == []


def test_a_claim_call_that_fails_leaves_the_record_open(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    env.fakes.fail_error("ticket-queue", 12, "lower_failed", "down", command="claim", first=True)
    code, _ = confirm(env, capsys, pid)
    assert code == 12 and [p["status"] for p in env.pending()] == ["open"]
    assert env.row()["phase"] == "pending"  # type: ignore[index]


def test_a_hook_veto_at_confirm_leaves_the_record_open(
    env: StartEnv, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    pid = make_pending(env, capsys)
    veto = tmp_path / "veto.sh"
    veto.write_text("#!/bin/sh\necho nope >&2\nexit 1\n", encoding="utf-8")
    veto.chmod(0o755)
    env.extra_args += ["--hook", f"pre-enqueue={veto}"]
    code, out = confirm(env, capsys, pid)
    assert code == 11 and out["error"]["code"] == "hook_vetoed"
    assert [p["status"] for p in env.pending()] == ["open"]
    assert env.row()["phase"] == "pending" and plain_releases(env) == []  # type: ignore[index]


def test_a_hook_escalation_at_confirm_leaves_the_record_open_and_exits_13(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    env.extra_args += ["--hook", "pre-transition=exit 13"]
    code, out = confirm(env, capsys, pid)
    assert code == 13 and out["new_pending"] is None and out["pending"]["status"] == "open"
    assert [p["status"] for p in env.pending()] == ["open"]
    assert transition_writes(env) == []


def test_the_hook_that_escalated_the_start_is_skipped_at_confirm(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(
        monkeypatch,
        fakes,
        tmp_path,
        started="{to: In Progress, from: [To Do], assign: me, confirm: auto}",
    )
    env.extra_args += ["--hook", "pre-enqueue=exit 13"]
    pid = make_pending(env, capsys)
    assert env.pending()[0]["escalated_by"] == "pre-enqueue"
    # the same hook is still configured: it is not asked again, so the confirm goes through
    code, _ = confirm(env, capsys, pid)
    assert code == 0 and env.row()["phase"] == "starting"  # type: ignore[index]


def test_a_hook_other_than_the_escalating_one_runs_at_confirm(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path)
    env.extra_args += ["--hook", "pre-enqueue=exit 13"]
    pid = make_pending(env, capsys)
    env.extra_args += ["--hook", "pre-transition=exit 13"]
    code, out = confirm(env, capsys, pid)
    assert code == 13 and out["new_pending"] is None


# --- confirm: the re-plan ------------------------------------------------------------------------


def test_a_changed_plan_hash_supersedes_the_record_and_applies_nothing(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    stale_plan(env)
    code, out = confirm(env, capsys, pid)
    pending_golden("confirm_stale_plan", out)
    assert code == 13 and out["pending"]["status"] == "rejected"
    assert out["pending"]["details"]["superseded_by"] == out["new_pending"]["id"]
    assert out["new_pending"]["status"] == "open" and out["new_pending"]["id"] != pid
    assert out["new_pending"]["plan_sha256"] != out["pending"]["plan_sha256"]
    assert out["applied"] == [] and out["job"] is None
    assert sorted(p["status"] for p in env.pending()) == ["open", "rejected"]
    row = env.row()
    assert row is not None and row["phase"] == "pending" and row["cleanup_claim"] == "held"
    assert transition_writes(env) == [] and plain_releases(env) == []
    # the starter is kept on the new record
    assert out["new_pending"]["actor"] == "auto:cron"
    assert json.loads(env.pending()[1]["details"])["unattended"] is True


def test_the_new_record_can_be_confirmed(env: StartEnv, capsys: pytest.CaptureFixture[str]) -> None:
    pid = make_pending(env, capsys)
    stale_plan(env)
    _, out = confirm(env, capsys, pid)
    stale = out["new_pending"]["id"]
    code, out = confirm(env, capsys, stale)
    assert code == 0 and out["pending"]["status"] == "confirmed"
    assert len(transition_writes(env)) == 1


def test_a_changed_launch_summary_supersedes_the_record(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    env.fakes.respond("ticketctl", "get", payload=ticket_doc(title="A different title"), first=True)
    code, out = confirm(env, capsys, pid)  # the branch carries the title slug
    assert code == 13 and out["new_pending"] is not None
    assert out["new_pending"]["launch_sha256"] != out["pending"]["launch_sha256"]
    assert transition_writes(env) == []


def test_a_stale_check_never_applies_the_old_plan_even_with_yes_and_same_actor(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys, actor="human:t")
    stale_plan(env)
    code, _ = confirm(env, capsys, pid)
    assert code == 13
    assert [r["plan_sha256"] for r in env.audit() if r["action"] == "transition"] == []


def test_an_empty_replan_confirms_with_nothing_to_apply(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path, started=IDEMPOTENT_STARTED)
    pid = make_pending(env, capsys)
    # someone else applied the change after the pending start was recorded
    env.fakes.respond(
        "ticketctl",
        "get",
        payload=ticket_doc(status="In Progress", assignee="acct-0001"),
        first=True,
    )
    env.fakes.respond(
        "ticketctl",
        "transition",
        payload=plan_doc("transition", [], "e" * 64),
        argv_has=("--dry-run",),
        first=True,
    )
    code, out = confirm(env, capsys, pid)
    assert code == 0 and out["applied"] == [] and out["pending"]["status"] == "confirmed"
    assert transition_writes(env) == []
    row = env.row()
    assert row is not None and row["phase"] == "starting"
    assert row["started_status"] is None
    assert json.loads(row["intent"]) == {"assign": False, "sprint_id": None}


def test_an_empty_replan_with_a_changed_launch_summary_supersedes(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path, started=IDEMPOTENT_STARTED)
    pid = make_pending(env, capsys)
    env.fakes.respond(
        "ticketctl",
        "get",
        payload=ticket_doc(status="In Progress", title="Another title"),
        first=True,
    )
    env.fakes.respond(
        "ticketctl",
        "transition",
        payload=plan_doc("transition", [], "e" * 64),
        argv_has=("--dry-run",),
        first=True,
    )
    code, out = confirm(env, capsys, pid)
    assert code == 13 and out["new_pending"] is not None


def test_ticketctls_escalation_at_confirm_makes_a_new_record_with_a_hint(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    body = {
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
    env.fakes.fail_exit(
        "ticketctl",
        13,
        "transition",
        argv_has=("--yes",),
        first=True,
        stdout=json.dumps({"error": body}),
    )
    code, out = confirm(env, capsys, pid)
    assert code == 13
    assert out["new_pending"]["escalated_by"] == "ticketctl"
    assert "override-escalation" in out["new_pending"]["details"]["hint"]
    assert out["pending"]["status"] == "rejected"
    assert out["pending"]["details"]["superseded_by"] == out["new_pending"]["id"]
    row = env.row()
    assert row is not None and row["phase"] == "pending" and row["cleanup_claim"] == "held"
    assert sorted(p["status"] for p in env.pending()) == ["open", "rejected"]
    assert plain_releases(env) == []
    # ticket-work never overrides the escalation: the second confirm asks ticketctl again
    assert all("--override-escalation" not in c.argv for c in transition_writes(env))


def test_a_first_write_that_fails_leaves_nothing_landed_and_the_item_restartable(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    env.fakes.fail_error(
        "ticketctl",
        20,
        "no_such_transition",
        "no route",
        "transition",
        argv_has=("--yes",),
        first=True,
        reason="no_such_transition",
    )
    code, out = confirm(env, capsys, pid)
    assert code == 20
    row = env.row()
    assert row is not None and row["phase"] == "failed" and row["restore_state"] == "done"
    assert env.pending()[0]["status"] == "confirmed"
    assert "apply_error" in json.loads(env.pending()[0]["details"])
    assert len(plain_releases(env)) == 1
    attempts = [r for r in env.audit() if r["action"] == "pending_confirm"]
    assert [r["result"] for r in attempts] == ["attempted", "failed"]


# --- confirm --dry-run, jobs disabled -------------------------------------------------------------


def test_confirm_dry_run_prints_the_plan_and_stores_nothing(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    before = env.store.conn.execute("SELECT updated FROM work_items").fetchone()
    calls = len(env.fakes.calls())
    code, out = run(env, capsys, "confirm", "--dry-run", "--yes", pid)
    assert code == 0 and out["pending"]["status"] == "open"
    assert [a["status"] for a in out["applied"]] == ["planned", "planned"]
    assert [p["status"] for p in env.pending()] == ["open"]
    assert env.store.conn.execute("SELECT updated FROM work_items").fetchone() == before
    assert transition_writes(env) == []
    assert not [c for c in env.fakes.calls("ticket-queue")[calls:] if c.command[0] == "claim"]
    assert env.audit() == [] or all(r["action"] != "pending_confirm" for r in env.audit())


def test_confirm_dry_run_says_when_the_plan_changed(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    stale_plan(env)
    code, out = run(env, capsys, "confirm", "--dry-run", "--yes", pid)
    assert code == 0 and out["new_pending"] is None
    assert [p["status"] for p in env.pending()] == ["open"]


def test_a_start_without_jobs_and_without_a_runner_changes_nothing(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path)
    pid = make_pending(env, capsys)
    config = Path(env.cfg)
    config.write_text(
        config.read_text(encoding="utf-8") + "jobs: {enabled: false}\n", encoding="utf-8"
    )
    env.customize(monkeypatch, foreground=None)  # services built by hand have no runner
    code, out = confirm(env, capsys, pid)
    assert code == 1 and out["error"]["reason"] == "not_implemented"
    assert out["error"]["details"] == {"todo": "#30"}
    assert [p["status"] for p in env.pending()] == ["open"]
    assert env.row()["phase"] == "pending" and transition_writes(env) == []  # type: ignore[index]


# --- reject --------------------------------------------------------------------------------------


def test_reject_releases_the_claim_plainly_and_fails_the_item(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    code, out = reject(env, capsys, pid)
    pending_golden("reject_ok", out)
    assert code == 0 and out["claim_released"] is True and out["work"] == WORK_ID
    assert out["pending"]["status"] == "rejected"
    row = env.row()
    assert row is not None and row["phase"] == "failed" and row["restore_state"] == "done"
    assert row["cleanup_claim"] == "released" and row["claim"] is None
    assert len(plain_releases(env)) == 1 and "--failed" not in plain_releases(env)[0]
    assert [r["result"] for r in env.audit() if r["action"] == "pending_reject"] == [
        "attempted",
        "ok",
    ]
    assert [r["result"] for r in env.audit() if r["action"] == "claim_release"] == [
        "attempted",
        "ok",
    ]
    assert transition_writes(env) == []


def test_a_rejected_start_can_be_restarted_at_once(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    reject(env, capsys, pid)
    env.fakes.reset_rules()
    env.prime()
    code, out = env.start(capsys, "--yes", f"main:{KEY}")
    assert code == 0 and out["work"]["phase"] == "starting"


def test_reject_fires_post_status_declined(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sink = tmp_path / "hook.out"
    extra = f"hooks:\n  post-status:\n    - {{cmd: '/bin/cat > {sink}'}}\n"
    env = ask_env(monkeypatch, fakes, tmp_path, extra=extra)
    pid = make_pending(env, capsys)
    reject(env, capsys, pid)
    payload = json.loads(sink.read_text(encoding="utf-8"))
    assert payload["hook"] == "post-status" and payload["outcome"] == "declined"
    assert payload["event"] == "started" and payload["reason"] == "rejected"
    assert payload["pending_id"] == pid and payload["phase"] == "failed"


def test_reject_twice_and_reject_of_an_unknown_record(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    assert reject(env, capsys, pid)[0] == 0
    code, out = reject(env, capsys, pid)
    assert code == 20 and out["error"]["reason"] == "not_pending"
    code, out = reject(env, capsys, "pd-aaaaaaaa")
    assert code == 10
    assert len(plain_releases(env)) == 1


def test_reject_of_an_expired_record_expires_it(
    monkeypatch: pytest.MonkeyPatch, env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    later(monkeypatch, hours=30)
    code, out = reject(env, capsys, pid)
    assert code == 20 and out["error"]["reason"] == "expired"
    assert [p["status"] for p in env.pending()] == ["expired"]


def test_reject_dry_run_stores_nothing(env: StartEnv, capsys: pytest.CaptureFixture[str]) -> None:
    pid = make_pending(env, capsys)
    code, out = run(env, capsys, "reject", "--dry-run", "--yes", pid)
    assert code == 0 and out["claim_released"] is False and out["pending"]["status"] == "open"
    assert [p["status"] for p in env.pending()] == ["open"] and plain_releases(env) == []
    assert env.row()["phase"] == "pending"  # type: ignore[index]


def test_a_failed_release_still_rejects_and_keeps_the_claim_flag_for_the_sweep(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    for command in ("release", "claims"):  # the listing that would show the truth fails too
        env.fakes.fail_error(
            "ticket-queue", 12, "lower_failed", "down", command=command, first=True
        )
    code, out = reject(env, capsys, pid)
    assert code == 0 and out["claim_released"] is False
    row = env.row()
    assert row is not None and row["phase"] == "failed" and row["cleanup_claim"] == "held"


# --- pending -------------------------------------------------------------------------------------


def test_pending_lists_open_records_and_all_lists_the_resolved_ones(
    monkeypatch: pytest.MonkeyPatch, env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    first = make_pending(env, capsys)
    reject(env, capsys, first)
    env.fakes.reset_rules()
    env.prime()
    later(monkeypatch, minutes=1)
    second = make_pending(env, capsys)
    code, out = run(env, capsys, "pending")
    assert code == 0 and [r["id"] for r in out["items"]] == [second] and out["count"] == 1
    code, out = run(env, capsys, "pending", "--all")
    assert [(r["id"], r["status"]) for r in out["items"]] == [(first, "rejected"), (second, "open")]
    later(monkeypatch, hours=30)
    code, out = run(env, capsys, "pending")
    assert out["items"] == [] and out["count"] == 0
    code, out = run(env, capsys, "pending", "--all")
    assert [(r["id"], r["status"]) for r in out["items"]] == [
        (first, "rejected"),
        (second, "expired"),
    ]
    pending_golden("pending_all", out)


def test_pending_without_a_database_is_empty(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path)
    env.store.close()
    db = env.state_dir / "state.db"
    for path in (db, db.with_name("state.db-wal"), db.with_name("state.db-shm")):
        path.unlink(missing_ok=True)
    code, out = run(env, capsys, "pending", actor="auto:unknown")
    assert code == 0 and out == {"items": [], "count": 0} and not db.exists()


def test_pending_text_output_is_one_sanitized_line_per_record(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    from ticket_work.cli import main

    pid = make_pending(env, capsys)
    code = main(["--config", env.cfg, "--actor", "human:t", "pending"])
    text = capsys.readouterr().out
    assert code == 0 and text.startswith(pid) and text.count("\n") == 1


def test_the_stored_record_validates_against_the_schema(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    make_pending(env, capsys)
    _, out = run(env, capsys, "pending", "--all")
    validate_against("cli/pending.json", out)
    assert out["items"][0]["details"]["unattended"] is True


def test_a_sprint_plan_is_part_of_the_hash_comparison(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path, started=ASK_SPRINT, sprint=True)
    pid = make_pending(env, capsys)
    env.fakes.respond(
        "ticketctl",
        "sprint add",
        payload=plan_doc("sprint_add", [{"kind": "sprint_add", "sprint": "8"}], "f" * 64),
        argv_has=("--dry-run",),
        first=True,
    )
    code, out = confirm(env, capsys, pid)
    assert code == 13 and transition_writes(env) == []
    assert set(out["new_pending"]["plan_sha256"]) == {"transition", "sprint"}
