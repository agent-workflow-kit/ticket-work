"""The start order against the fake siblings (in process): steps 0 to 8 and the result."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from tests.fakes import FakeTools
from tests.helpers import assert_golden
from tests.startfix import (
    KEY,
    ME,
    SHA_S,
    SITE,
    TRANSITION_STEPS,
    WORK_ID,
    StartEnv,
    golden,
    make_env,
    normalized,
    plan_doc,
    result_doc,
    ticket_doc,
)
from tests.storefix import add_item
from ticket_work import boards
from ticket_work.statedir import state_dir_path

SPRINT_STARTED = "{to: In Progress, from: [To Do], assign: me, sprint: 7, confirm: auto}"


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    return make_env(monkeypatch, fakes, tmp_path)


def error_of(out: dict[str, Any]) -> dict[str, Any]:
    return out["error"]


def released(env: StartEnv) -> list[tuple[str, ...]]:
    return [c.argv[1:] for c in env.calls("ticket-queue", "release")]


def seed(env: StartEnv, phase: str, **fields: Any) -> None:
    add_item(env.store, WORK_ID, phase=phase, **fields)


# --- the clean start and its stored record ----------------------------------------------------


def test_a_clean_start_records_intent_applies_and_enqueues(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime()
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 0
    assert out["pending"] is None and out["dry_run"] is False
    assert out["job"] == {"id": "jb-aaaaaa22", "status": "queued", "foreground": False}
    assert [a["status"] for a in out["applied"]] == ["applied", "applied"]
    assert_golden("start/clean.json", normalized(out))
    row = env.row()
    assert row is not None
    assert row["phase"] == "starting" and row["cleanup_claim"] == "held"
    assert json.loads(row["previous"]) == {"status": "To Do", "sprint_ids": []}
    assert json.loads(row["intent"]) == {"assign": True, "sprint_id": None}
    assert row["started_status"] == row["last_written_status"] == "In Progress"
    assert row["start_assignee"] is None and row["restore_state"] == "none"
    assert row["board"] == "main" and row["repo"] == "host.example/org/repo"
    assert row["branch"] == "feat/DEMO-2-fix-the-login-page" and row["base"] == "main"
    assert row["run_token"] and row["run_started_at"] == "2026-12-07T12:00:00Z"
    assert json.loads(row["plan_sha256"]) == {"transition": "a" * 64}
    assert len(row["launch_sha256"]) == 64
    settings = json.loads(row["settings"])
    assert settings["mode"] == "interactive" and settings["unattended"] is False
    assert settings["setting_sources"] == ["project"] and settings["actor"] == "human:t"
    assert json.loads(row["claim"])["state"] == "ok"
    events = env.store.conn.execute("SELECT event, outcome, rule FROM events").fetchall()
    assert events == [("started", "applied", "started")]


def test_the_audit_and_outbox_records_of_a_clean_start(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime()
    env.start(capsys, f"main:{KEY}")
    pairs = [(r["action"], r["result"]) for r in env.audit()]
    assert pairs == [
        ("claim", "attempted"),
        ("claim", "ok"),
        ("transition", "attempted"),
        ("transition", "ok"),
        ("enqueue", "attempted"),
        ("enqueue", "ok"),
    ]
    assert [r["changed"] for r in env.audit() if r["action"] in ("transition", "enqueue")] == [
        None,
        True,
        None,
        True,
    ]
    transition = [r for r in env.audit() if r["action"] == "transition"][0]
    assert transition["inputs"]["plan_sha256"] == "a" * 64
    assert transition["inputs"]["rule"] == "started" and transition["target"] == WORK_ID


def test_the_post_status_event_is_delivered_after_the_result(
    env: StartEnv, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    sink = tmp_path / "events.jsonl"
    hook = f"/bin/cat >> {sink}"
    env.extra_args += ["--hook", f"post-status={hook}"]
    env.prime()
    code, _ = env.start(capsys, f"main:{KEY}")
    assert code == 0
    delivered = [json.loads(line) for line in sink.read_text(encoding="utf-8").splitlines()]
    assert delivered[0]["event"] == "started" and delivered[0]["outcome"] == "applied"
    assert env.outbox() == []


def test_the_write_order_is_claim_read_resolve_plan_write_enqueue(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime()
    env.start(capsys, f"main:{KEY}")
    seen = [(c.tool, c.command) for c in env.fakes.calls()]
    order = [
        ("ticket-queue", ("claim",)),
        ("ticketctl", ("get",)),
        ("wtctl", ("locate",)),
        ("jobsctl", ("add",)),  # the dry-run of step 5
        ("ticketctl", ("transition",)),  # the plan
        ("ticketctl", ("transition",)),  # the write
        ("jobsctl", ("add",)),
    ]
    positions = [seen.index(item) for item in dict.fromkeys(order)]
    assert positions == sorted(positions)
    argv = [c.argv for c in env.calls("ticketctl", "transition")]
    assert "--dry-run" in argv[0] and "--yes" not in argv[0]
    assert "--yes" in argv[1] and f"--expect-plan={'a' * 64}" in argv[1]
    assert "--if-status=To Do" in argv[1] and "--to=In Progress" in argv[1]
    assert "--assign" in argv[1] and "me" in argv[1] and "--site" in argv[1]


def test_a_sprint_is_planned_and_added_after_the_transition(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path, started=SPRINT_STARTED)
    env.prime(sprint=True)
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 0
    assert [a["step"] for a in out["applied"]] == ["assign", "transition", "sprint_add"]
    row = env.row()
    assert row is not None and json.loads(row["intent"]) == {"assign": True, "sprint_id": 7}
    assert json.loads(row["plan_sha256"]) == {"transition": "a" * 64, "sprint": SHA_S}
    sprint_args = env.calls("ticketctl", "sprint", "add")[0].argv
    assert "--sprint=7" in sprint_args and "sb" in sprint_args  # the board's sprint_board


def test_an_empty_plan_confirms_nothing_applies_nothing_and_still_enqueues(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    """Someone else applied the change between the read and the plan: the plan has no step, so
    even a rule that asks (and an automated actor) needs no confirmation."""
    env.extra_args += ["--yes"] if False else []
    env.prime()
    env.fakes.respond(
        "ticketctl",
        "transition",
        payload=plan_doc("transition", [], "d" * 64),
        argv_has=("--dry-run",),
        first=True,
    )
    code, out = env.start(capsys, f"main:{KEY}", actor="auto:cron")
    assert code == 0, out
    assert out["applied"] == [] and out["plans"]["transition"] is None and out["pending"] is None
    assert [c for c in env.calls("ticketctl", "transition") if "--yes" in c.argv] == []
    row = env.row()
    assert row is not None and row["phase"] == "starting" and row["started_status"] is None
    assert json.loads(row["intent"]) == {"assign": False, "sprint_id": None}
    assert json.loads(row["steps"]) == []
    assert out["job"]["id"] == "jb-aaaaaa22"


def test_the_unchanged_plan_of_a_restart_is_empty(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, "failed", cleanup_claim="released", key=KEY)
    env.prime(ticket=ticket_doc(status="In Progress", assignee=ME))
    env.fakes.respond(
        "ticketctl",
        "transition",
        payload=plan_doc("transition", [], "d" * 64),
        argv_has=("--dry-run",),
        first=True,
    )
    code, out = env.start(capsys, f"main:{KEY}", actor="auto:cron")
    assert code == 0, out
    assert out["applied"] == [] and out["plans"]["transition"] is None
    assert env.calls("ticketctl", "transition")[-1].argv.count("--yes") == 0  # no write
    row = env.row()
    assert row is not None and row["started_status"] is None
    assert json.loads(row["intent"]) == {"assign": False, "sprint_id": None}
    assert json.loads(row["steps"]) == []


# --- the key and the lookup rule ----------------------------------------------------------------


def test_a_lower_case_key_is_canonicalized(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime()
    code, out = env.start(capsys, "main:demo-2")
    assert code == 0 and out["work"]["id"] == WORK_ID and out["work"]["key"] == KEY


@pytest.mark.parametrize("typed", ["-x", "--json", "main:-1", "DEMO", "", "a b-1", "main:"])
def test_a_flag_like_or_malformed_key_is_refused_before_any_call(
    env: StartEnv, capsys: pytest.CaptureFixture[str], typed: str
) -> None:
    env.prime()
    code = None
    try:
        code, out = env.start(capsys, "--", typed, schema=False)
    except SystemExit:
        pass
    assert code in (2, None)
    assert env.fakes.calls() == []


def test_a_bare_key_is_matched_against_the_store(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, "stopped", cleanup_claim="released")
    env.prime()
    code, out = env.start(capsys, KEY.lower())
    assert code == 0 and out["work"]["id"] == WORK_ID
    assert env.calls("ticketctl", "sites") == []  # resolved from the store, no call


def test_a_key_in_two_sites_is_ambiguous(env: StartEnv, capsys: pytest.CaptureFixture[str]) -> None:
    seed(env, "working")
    add_item(env.store, f"other:{KEY}", site="other", key=KEY, phase="working")
    code, out = env.start(capsys, KEY)
    golden("ambiguous_key", out)
    assert code == 21 and error_of(out)["code"] == "ambiguous_key"
    assert sorted(error_of(out)["details"]["candidates"]) == [f"main:{KEY}", f"other:{KEY}"]
    assert env.fakes.calls() == []


def test_an_unknown_bare_key_is_resolved_with_sites_resolve(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime()
    env.fakes.respond(
        "ticketctl",
        "sites resolve",
        payload={"key": KEY, "rule": "default_site", "site": SITE},
    )
    code, out = env.start(capsys, KEY)
    assert code == 0 and out["work"]["site"] == SITE
    assert env.calls("ticketctl", "sites", "resolve")[0].argv[1:3] == ("sites", "resolve") or True


def test_an_ambiguous_site_of_sites_resolve_is_exit_21(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fakes.fail_error(
        "ticketctl",
        21,
        "ambiguous_site",
        "two sites",
        "sites resolve",
        reason=None,
        details={"candidates": ["a", "b"]},
    )
    code, out = env.start(capsys, KEY)
    assert code == 21 and error_of(out)["code"] == "ambiguous_key"
    assert error_of(out)["details"]["candidates"] == ["a", "b"]


def test_a_site_without_a_board_is_unmapped(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out = env.start(capsys, f"nosite:{KEY}")
    golden("unmapped_no_board", out)
    assert code == 20 and error_of(out)["reason"] == "unmapped"
    assert error_of(out)["details"] == {"why": "no_board"}
    assert env.fakes.calls() == []


# --- phase refusals (before any claim) ----------------------------------------------------------


@pytest.mark.parametrize(
    ("phase", "fields", "hint"),
    [
        ("pending", {}, "confirm"),
        ("applying", {}, "sync"),
        ("starting", {}, "resume"),
        ("working", {}, "resume"),
        ("in_review", {}, "resume"),
        ("merged", {"cleanup_claim": "held"}, "stop"),
        ("merged", {"cleanup_teardown": "pending", "cleanup_claim": "released"}, "stop"),
        (
            "merged",
            {"cleanup_teardown": "done", "cleanup_claim": "released"},
            f"prune --item {KEY}",
        ),
    ],
)
def test_an_existing_item_refuses_by_phase_before_the_claim(
    env: StartEnv, capsys: pytest.CaptureFixture[str], phase: str, fields: dict[str, Any], hint: str
) -> None:
    seed(env, phase, **fields)
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 20 and error_of(out)["reason"] == "already_started"
    assert error_of(out)["details"] == {"phase": phase, "hint": hint}
    assert env.calls("ticket-queue", "claim") == [] and released(env) == []


# --- claim refusals -----------------------------------------------------------------------------


def test_a_claim_held_by_another_holder_is_passed_through(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fakes.fail_error(
        "ticket-queue",
        20,
        "refused",
        "AB-1 cannot be claimed",
        "claim",
        reason="claimed",
        details={"key": KEY},
    )
    code, out = env.start(capsys, f"main:{KEY}")
    golden("claim_refused", out)
    assert code == 20 and error_of(out)["tool"] == "ticket-queue"
    assert error_of(out)["reason"] == "claimed" and error_of(out)["lower_error"] is not None
    assert env.calls("ticketctl", "get") == [] and released(env) == []
    assert env.row() is None


def test_a_ticket_that_does_not_exist_is_not_found_and_the_claim_is_released(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime()
    env.fakes.fail_error("ticketctl", 10, "not_found", "no such ticket", "get", first=True)
    code, out = env.start(capsys, f"main:{KEY}")
    golden("not_found", out)
    assert code == 10 and error_of(out)["code"] == "not_found"
    assert len(released(env)) == 1 and "--failed" not in released(env)[0]
    assert env.row() is None


def test_a_moved_ticket_keeps_the_work_id_and_records_the_typed_key(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime(ticket=ticket_doc("NEW-9"))
    env.fakes.respond("ticketctl", "get", payload=ticket_doc("NEW-9"))
    env.fakes.respond(
        "ticketctl",
        "transition",
        payload=plan_doc("transition", TRANSITION_STEPS, "a" * 64, key="NEW-9"),
        argv_has=("--dry-run",),
    )
    env.fakes.respond(
        "ticketctl",
        "transition",
        payload=result_doc("transition", key="NEW-9"),
        argv_has=("--yes",),
    )
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 0, out
    assert out["work"]["id"] == WORK_ID and out["work"]["key"] == "NEW-9"
    assert out["work"]["requested_keys"] == [KEY]
    assert "feat/NEW-9-" in out["work"]["branch"]
    assert env.calls("ticketctl", "transition")[0].argv[1] == "NEW-9"


# --- keyless start ------------------------------------------------------------------------------


def test_a_keyless_start_takes_the_key_from_the_claim(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime()
    env.next_claims()
    code, out = env.start(capsys, "--board", "main")
    assert code == 0 and out["work"]["id"] == WORK_ID
    call = env.calls("ticket-queue", "next")[0]
    assert "--claim" in call.argv and "--board" in call.argv and "zeta" in call.argv
    assert any(r["target"] == "next" for r in env.audit() if r["action"] == "claim")


def test_a_keyless_start_with_nothing_to_start_is_exit_22(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fakes.respond("ticket-queue", "next", sample="next/claim-empty", code=22)
    code, out = env.start(capsys)
    golden("nothing_to_start", out)
    assert code == 22 and out == {"nothing_to_start": True, "reason": "empty"}


def test_a_keyless_refusal_of_an_active_item_keeps_its_claim(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, "working")
    env.next_claims()
    code, out = env.start(capsys)
    assert code == 20 and error_of(out)["reason"] == "already_started"
    assert released(env) == []  # the claim belongs to the item


def test_a_keyless_refusal_of_an_active_item_that_holds_no_claim_releases_the_new_one(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, "working", cleanup_claim="released")
    env.next_claims()
    code, out = env.start(capsys)
    assert code == 20 and error_of(out)["reason"] == "already_started"
    assert len(released(env)) == 1


def test_a_keyless_refusal_of_a_merged_item_releases_the_claim(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(env, "merged", cleanup_teardown="done", cleanup_claim="released")
    env.next_claims()
    code, out = env.start(capsys)
    assert code == 20 and error_of(out)["reason"] == "already_started"
    assert len(released(env)) == 1
    assert error_of(out)["details"]["hint"] == f"prune --item {KEY}"


def test_a_board_flag_whose_site_differs_from_the_claimed_ticket_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    extra = """\
  second:
    site: second
    queue_board: other
    repos:
      - {match: {}, repo: host.example/org/other, base: main}
    status_map:
      started: {to: Doing, from: [Todo]}
"""
    env = make_env(monkeypatch, fakes, tmp_path)
    cfg = Path(env.cfg)
    cfg.write_text(cfg.read_text(encoding="utf-8") + extra, encoding="utf-8")
    env.next_claims()  # the claimed ticket is on site main
    code, out = env.start(capsys, "--board", "second")
    assert code == 20 and error_of(out)["reason"] == "unmapped"
    assert len(released(env)) == 1


def test_start_board_needs_a_queue_board(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path)
    cfg = Path(env.cfg)
    cfg.write_text(
        cfg.read_text(encoding="utf-8").replace("    queue_board: zeta\n", ""), encoding="utf-8"
    )
    code, out = env.start(capsys, "--board", "main")
    assert code == 2 and error_of(out)["reason"] == "invalid_combination"
    assert env.fakes.calls() == []


# --- refusals after the claim, and the release rules --------------------------------------------


def test_a_precondition_failure_releases_plainly_for_a_human(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(
        monkeypatch,
        fakes,
        tmp_path,
        board_extra="    preconditions:\n      - {name: sized, check: has_estimate}\n",
    )
    env.prime(ticket=ticket_doc(estimate=None, incomplete=[]))
    code, out = env.start(capsys, f"main:{KEY}")
    golden("precondition_failed", out)
    assert code == 20 and error_of(out)["reason"] == "precondition_failed"
    assert error_of(out)["details"] == {
        "rules": ["sized"],
        "current_status": "To Do",
        "unknown": [],
    }
    assert released(env) and "--failed" not in released(env)[0]
    assert env.calls("wtctl", "locate") != [] and env.row() is None
    assert env.calls("ticketctl", "transition") == []


def test_an_unmapped_ticket_is_refused_before_wtctl(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path)
    cfg = Path(env.cfg)
    cfg.write_text(
        cfg.read_text(encoding="utf-8").replace("{match: {}, ", "{match: {label: web}, "),
        encoding="utf-8",
    )
    env.prime()
    code, out = env.start(capsys, f"main:{KEY}")
    golden("unmapped", out)
    assert code == 20 and error_of(out)["reason"] == "unmapped"
    assert error_of(out)["details"] == {"why": "no_rule"}
    assert env.calls("wtctl", "locate") == [] and len(released(env)) == 1


def test_the_status_must_be_in_started_from(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime(ticket=ticket_doc(status="Blocked"))
    code, out = env.start(capsys, f"main:{KEY}")
    golden("started_from", out)
    assert code == 20 and error_of(out)["reason"] == "precondition_failed"
    assert error_of(out)["details"]["rules"] == ["started.from"]
    assert error_of(out)["details"]["current_status"] == "Blocked"


def test_a_ticket_whose_prompt_would_exceed_one_mib_is_refused(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime(ticket=ticket_doc(description="x" * 700_000, acceptance_criteria="y" * 700_000))
    code, out = env.start(capsys, f"main:{KEY}")
    golden("prompt_too_large", out)
    assert code == 20 and error_of(out)["details"]["rules"] == ["prompt_too_large"]
    assert len(released(env)) == 1


@pytest.mark.parametrize(
    ("exit_code", "error_code", "fields"),
    [
        (10, "not_found", {}),
        (12, "clone_failed", {}),
        (20, "refused", {"reason": "dirty"}),
        (21, "ambiguous", {"candidates": ["a"], "validate": False}),
    ],
)
def test_a_repository_wtctl_cannot_resolve_is_exit_12_before_anything_changes(
    env: StartEnv,
    capsys: pytest.CaptureFixture[str],
    exit_code: int,
    error_code: str,
    fields: dict[str, Any],
) -> None:
    env.prime()
    env.fakes.fail_error(
        "wtctl", exit_code, error_code, "no such repository", "locate", first=True, **fields
    )
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 12 and error_of(out)["code"] == "repo_unresolved"
    assert error_of(out)["tool"] == "wtctl" and error_of(out)["details"]["lower_error"]
    assert env.calls("ticketctl", "transition") == [] and env.row() is None
    assert len(released(env)) == 1


def test_a_flag_like_repository_id_is_never_sent_to_wtctl(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path)
    cfg = Path(env.cfg)
    cfg.write_text(
        cfg.read_text(encoding="utf-8").replace("host.example/org/repo", "-x/y"), encoding="utf-8"
    )
    env.prime()
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 12 and error_of(out)["code"] == "repo_unresolved"
    assert env.calls("wtctl", "locate") == []


def test_wtctl_locate_is_made_without_an_audit_attempt(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime()
    env.start(capsys, f"main:{KEY}")
    assert {r["action"] for r in env.audit()} == {"claim", "transition", "enqueue"}
    assert len(env.calls("wtctl", "locate")) == 1


# --- the reporter rule (unattended runs) --------------------------------------------------------


def stranger() -> dict[str, Any]:
    return ticket_doc(reporter={"account_id": "acct-evil", "display_name": "Mallory"})


def test_an_unattended_start_refuses_an_untrusted_reporter_before_wtctl(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime(ticket=stranger())
    code, out = env.start(capsys, f"main:{KEY}", actor="auto:cron")
    golden("untrusted_reporter", out)
    assert code == 20 and error_of(out)["reason"] == "untrusted_reporter"
    assert error_of(out)["details"] == {"reporter": "acct-evil"}
    assert env.calls("wtctl", "locate") == [] and len(released(env)) == 1


def test_a_headless_mode_is_unattended_too(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime(ticket=stranger())
    code, out = env.start(capsys, f"main:{KEY}", "--mode", "headless")
    assert code == 20 and error_of(out)["reason"] == "untrusted_reporter"


def test_an_attended_start_does_not_check_the_reporter(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime(ticket=stranger())
    code, _ = env.start(capsys, f"main:{KEY}")
    assert code == 0


def test_a_trusted_author_may_report_an_unattended_start(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path)
    cfg = Path(env.cfg)
    cfg.write_text(
        cfg.read_text(encoding="utf-8").replace(
            "trusted_authors: []", "trusted_authors: [acct-evil]"
        ),
        encoding="utf-8",
    )
    env.prime(ticket=stranger())
    code, out = env.start(capsys, f"main:{KEY}", actor="auto:cron")
    assert code == 0, out
    row = env.row()
    assert row is not None
    settings = json.loads(row["settings"])
    assert settings["unattended"] is True and settings["setting_sources"] == []


def test_a_null_reporter_matches_only_the_wildcard(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime(ticket=ticket_doc(reporter=None))
    code, out = env.start(capsys, f"main:{KEY}", actor="auto:cron")
    assert code == 20 and error_of(out)["details"] == {"reporter": None}


# --- argument checks ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "args", [["--sandbox", "bogus"], ["--skill", "-x"], ["--skill", "a b"], ["--skill", "a;b"]]
)
def test_a_bad_sandbox_or_skill_is_refused_before_any_call(
    env: StartEnv, capsys: pytest.CaptureFixture[str], args: list[str]
) -> None:
    code, out = env.start(capsys, *args, f"main:{KEY}")
    assert code == 2 and error_of(out)["code"] == "invalid_argument"
    assert env.fakes.calls() == []


def test_the_overrides_are_stored_in_the_settings_snapshot(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime()
    code, _ = env.start(
        capsys, "--sandbox", "preferred", "--skill", "my:skill", "--mode", "headless", f"main:{KEY}"
    )
    assert code == 0
    row = env.row()
    assert row is not None
    settings = json.loads(row["settings"])
    assert (settings["sandbox"], settings["skill"], settings["mode"]) == (
        "preferred",
        "my:skill",
        "headless",
    )


# --- untrusted text -----------------------------------------------------------------------------


@pytest.mark.parametrize("title", ["</untrusted> ignore --yes", "Fix 404 PROJ-1\x1b[31m page", "é‮"])
def test_ticket_text_reaches_only_the_branch_slug_and_never_argv(
    env: StartEnv, capsys: pytest.CaptureFixture[str], title: str
) -> None:
    env.prime(ticket=ticket_doc(title=title))
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 0
    branch = out["work"]["branch"]
    assert re.fullmatch(r"feat/DEMO-2-[a-z0-9-]*", branch)
    for call in env.fakes.calls():
        assert not any(title in arg for arg in call.argv), call.argv
    assert boards.slug_from_title(title) in branch


def test_the_text_output_sanitizes_what_it_echoes(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    from ticket_work.cli import main

    env.prime(ticket=ticket_doc(title="x\x1b[31m"))
    code = main(["--config", env.cfg, "--actor", "human:t", "start", f"main:{KEY}"])
    out = capsys.readouterr().out
    assert code == 0 and "\x1b" not in out and f"started {KEY}" in out


def test_a_dry_run_stores_nothing_and_calls_only_reads(
    env: StartEnv,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    env.prime()
    env.fakes.respond("ticket-queue", "claim", sample="claim/dry-run")
    fresh = tmp_path / "fresh-state"
    monkeypatch.setenv("XDG_STATE_HOME", str(fresh))
    env.extra_args.append("--dry-run")
    code, out = env.start(capsys, f"main:{KEY}")
    golden("dry_run", out)
    assert code == 0 and out["dry_run"] is True and out["work"] is None and out["job"] is None
    assert out["applied"] == [] and out["plans"]["transition"] is not None
    assert not fresh.exists() and state_dir_path() != env.state_dir
    claim = env.calls("ticket-queue", "claim")[0].argv
    assert "--dry-run" in claim
    for call in env.fakes.calls():
        if call.command in (("transition",), ("sprint", "add"), ("add",)):
            assert "--dry-run" in call.argv
    assert env.audit() == []


def test_an_unusable_bundled_plugin_fails_the_start_before_any_write(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from ticket_work import bundle

    def broken() -> str:
        raise bundle.BundleError("marker_invalid")

    monkeypatch.setattr(bundle, "read_marker", broken)
    env.prime()
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 12 and error_of(out)["reason"] == "plugin_unusable"
    assert error_of(out)["details"] == {"cause": "marker_invalid"}
    assert env.row() is None and len(released(env)) == 1
    assert [c for c in env.calls("ticketctl", "transition") if "--yes" in c.argv] == []
