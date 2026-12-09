"""The restore flow: the compare matrix against live values, the reverts, deferrals, the claim
release, the record, the hook and the audit, called directly (the way the Repair step calls it) and
through ``start``'s failure paths."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.fakes import FakeTools
from tests.helpers import validate_against
from tests.restorefix import (
    OTHER,
    SHA_R,
    live,
    no_job,
    restore_direct,
    revert_plans,
    seed_item,
    sprint,
    writes,
)
from tests.startfix import (
    KEY,
    ME,
    WORK_ID,
    StartEnv,
    golden,
    make_env,
    plan_doc,
    result_doc,
    sample,
)
from tests.test_start_apply import SPRINT_STARTED, error_of, first_write_error, unknown_outcome
from ticket_work.claims import ReleaseMode
from ticket_work.startseams import RestoreRequest
from ticket_work.statedir import StateError


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    return make_env(monkeypatch, fakes, tmp_path)


def released(env: StartEnv) -> list[Any]:
    return env.calls("ticket-queue", "release")


def attention(env: StartEnv) -> list[dict[str, Any]]:
    row = env.row()
    assert row is not None
    return json.loads(row["attention"])


def restore_records(env: StartEnv) -> list[dict[str, Any]]:
    return [r for r in env.audit() if r["action"] == "restore"]


def ended(env: StartEnv, state: str, *, hook: bool = True) -> dict[str, Any]:
    """The item is ``failed`` with the claim released; the hook says ``state`` (a ``start`` has
    delivered its outbox rows by the time it returns: ``hook=False``)."""
    row = env.row()
    assert row is not None
    assert row["phase"] == "failed" and row["restore_state"] == state
    assert row["cleanup_claim"] == "released" and row["claim"] is None
    if hook:
        hooks = [p for h, p in env.outbox() if h == "post-start-failed"]
        assert len(hooks) == 1 and hooks[0]["restore_state"] == state
        assert hooks[0]["phase"] == "failed"
    return row


def untouched(env: StartEnv) -> None:
    """A deferral: nothing was released, stored or announced."""
    row = env.row()
    assert row is not None
    assert row["phase"] == "applying" and row["restore_state"] == "none"
    assert row["cleanup_claim"] == "held" and row["claim"] is not None
    assert released(env) == []
    assert env.outbox() == [] and attention(env) == []


# --- the compare matrix, called directly --------------------------------------------------------


def test_an_unchanged_ticket_is_reverted_and_the_claim_released_last(env: StartEnv) -> None:
    seed_item(
        env, intent={"assign": True, "sprint_id": 7}, previous={"status": "To Do", "sprint_ids": []}
    )
    live(env, sprints=[sprint(7)])
    revert_plans(env)
    result = restore_direct(env, cause="partial", release=ReleaseMode.FAILED)
    assert result.state == "done" and result.codes == () and result.claim_released
    transition = writes(env, "transition")
    assert len(transition) == 1
    assert "--to=To Do" in transition[0].argv and "--if-status=In Progress" in transition[0].argv
    assert f"--expect-plan={SHA_R}" in transition[0].argv
    assert len(writes(env, "update")) == 1 and "none" in writes(env, "update")[0].argv
    assert len(writes(env, "sprint", "remove")) == 1
    assert "--board" in writes(env, "sprint", "remove")[0].argv
    row = ended(env, "done")
    assert row["steps"]  # the display record of the start is kept
    assert len(released(env)) == 1 and "--failed" in released(env)[0].argv
    # the order of the calls: the compare and the reverts first, the release last
    names = [c.command for c in env.fakes.calls() if "--yes" in c.argv or c.command[0] == "release"]
    assert names[-1] == ("release",)
    # audit: one attempted/ok pair per write, signed by the restoring actor with the starter's id
    records = restore_records(env)
    assert [r["result"] for r in records] == ["attempted", "ok"] * 3
    assert {r["actor"] for r in records} == {"auto:sync"}
    assert records[0]["decision_id"] == ["start-by:auto:sync"]
    log = [
        json.loads(x)
        for x in (env.state_dir / "log.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [x["restore_state"] for x in log if x["event"] == "restore"] == ["done"]


def test_a_start_that_changed_nothing_the_ticket_shows_only_ends_the_item(env: StartEnv) -> None:
    seed_item(env, started_status=None, intent={"assign": False, "sprint_id": None})
    result = restore_direct(env)
    assert result.state == "done"
    assert env.calls("ticketctl") == [] and len(released(env)) == 1
    ended(env, "done")


def test_a_status_already_back_is_nothing_to_do(env: StartEnv) -> None:
    seed_item(env, intent={"assign": False, "sprint_id": None})
    live(env, status="To Do", assignee=None)
    revert_plans(env)
    result = restore_direct(env)
    assert result.state == "done" and writes(env, "transition") == []
    ended(env, "done")


def test_a_status_moved_by_someone_else_is_left_and_flagged_and_skips_the_rest(
    env: StartEnv,
) -> None:
    seed_item(env, intent={"assign": True, "sprint_id": 7})
    live(env, status="Done", sprints=[sprint(7)])
    revert_plans(env)
    result = restore_direct(env)
    assert result.state == "failed" and result.codes == ("status_moved",)
    assert [c for c in env.calls("ticketctl") if "--yes" in c.argv] == []  # nothing written
    ended(env, "failed")
    assert [(a["reason"], a["detail"]) for a in attention(env)] == [
        ("restore_failed", {"code": "status_moved"})
    ]
    assert len(released(env)) == 1  # the claim is not kept for a ticket someone else moved


def test_an_assignee_that_is_someone_else_is_left_and_the_status_still_reverts(
    env: StartEnv,
) -> None:
    seed_item(env)
    live(env, assignee=OTHER)
    revert_plans(env)
    result = restore_direct(env)
    assert result.state == "failed" and result.codes == ("assignee_changed",)
    assert len(writes(env, "transition")) == 1 and writes(env, "update") == []
    ended(env, "failed")


def test_an_empty_assignee_is_nothing_to_do(env: StartEnv) -> None:
    seed_item(env)
    live(env, assignee=None)
    revert_plans(env)
    assert restore_direct(env).state == "done"
    assert writes(env, "update") == []


@pytest.mark.parametrize(
    ("live_sprints", "previous", "code", "command"),
    [
        ([9], [], "sprints_changed", None),
        ([7, 8], [], "sprints_changed", None),
        ([7], [4, 5], "sprints_unrestorable", None),
        ([], [4, 5], "sprints_changed", None),
        ([7], [5], None, ("sprint", "add")),
        ([5], [5], None, None),
        ([], [], None, None),
        ([7], [], None, ("sprint", "remove")),
    ],
)
def test_the_sprint_compare(
    env: StartEnv,
    live_sprints: list[int],
    previous: list[int],
    code: str | None,
    command: tuple[str, ...] | None,
) -> None:
    seed_item(
        env,
        started_status=None,
        intent={"assign": False, "sprint_id": 7},
        previous={"status": "To Do", "sprint_ids": previous},
    )
    live(env, status="To Do", assignee=None, sprints=[sprint(i) for i in live_sprints])
    revert_plans(env)
    result = restore_direct(env)
    assert result.codes == ((code,) if code else ())
    assert result.state == ("failed" if code else "done")
    done = [
        c
        for c in env.calls("ticketctl", "sprint", "add")
        + env.calls("ticketctl", "sprint", "remove")
    ]
    done = [c for c in done if "--yes" in c.argv]
    assert [c.command for c in done] == ([command] if command else [])
    ended(env, result.state)


def test_a_closed_future_and_active_sprint_filter_follows_the_start(env: StartEnv) -> None:
    """Only active and future sprints count (the same filter that stored ``previous``)."""
    seed_item(
        env,
        started_status=None,
        intent={"assign": False, "sprint_id": 7},
        previous={"sprint_ids": []},
    )
    live(env, status="To Do", assignee=None, sprints=[sprint(7), sprint(3, "closed")])
    revert_plans(env)
    assert restore_direct(env).state == "done"
    assert len(writes(env, "sprint", "remove")) == 1


def test_a_closed_previous_sprint_cannot_be_restored(env: StartEnv) -> None:
    seed_item(
        env,
        started_status=None,
        intent={"assign": False, "sprint_id": 7},
        previous={"status": "To Do", "sprint_ids": [5]},
    )
    live(env, status="To Do", assignee=None, sprints=[sprint(7)])
    revert_plans(env)
    env.fakes.fail_error(
        "ticketctl",
        20,
        "sprint_closed",
        "closed",
        "sprint add",
        reason="sprint_closed",
        first=True,
        argv_has=("--dry-run",),
    )
    result = restore_direct(env)
    assert result.codes == ("sprint_closed",)
    assert [(a["reason"], a["detail"]) for a in attention(env)] == [
        ("restore_failed", {"code": "sprint_closed"})
    ]


def test_a_gone_or_hidden_ticket_is_flagged_and_nothing_is_written(env: StartEnv) -> None:
    seed_item(env)
    live(env)
    env.fakes.fail_error(
        "ticketctl",
        10,
        "not_found",
        "gone",
        "get",
        first=True,
        argv_has=("status,assignee,sprints",),
    )
    result = restore_direct(env)
    assert result.state == "failed" and result.codes == ("step_failed",)
    assert [c for c in env.calls("ticketctl") if "--yes" in c.argv] == []
    ended(env, "failed")


@pytest.mark.parametrize("incomplete", ["status", "assignee", "sprints"])
def test_a_field_the_read_could_not_give_defers_the_restore(env: StartEnv, incomplete: str) -> None:
    seed_item(env, intent={"assign": True, "sprint_id": 7})
    live(env, sprints=[], incomplete=[incomplete])
    revert_plans(env)
    assert restore_direct(env).state == "deferred"
    assert [c for c in env.calls("ticketctl") if "--yes" in c.argv] == []
    untouched(env)


@pytest.mark.parametrize("tool_command", [("ticketctl", "get"), ("ticketctl", "whoami")])
def test_a_transient_read_failure_defers_without_releasing(
    env: StartEnv, tool_command: tuple[str, str]
) -> None:
    seed_item(env)
    live(env)
    revert_plans(env)
    env.fakes.fail_error(
        tool_command[0],
        12,
        "timeout",
        "slow",
        tool_command[1],
        first=True,
        retryable=True,
    )
    assert restore_direct(env).state == "deferred"
    untouched(env)


def test_a_tool_that_cannot_run_defers(env: StartEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_item(env)
    live(env)
    monkeypatch.setenv("PATH", str(env.tmp_path / "nowhere"))
    assert restore_direct(env).state == "deferred"
    untouched(env)


def test_a_plan_the_lower_tool_refuses_is_a_flagged_step_and_later_steps_still_run(
    env: StartEnv,
) -> None:
    seed_item(env)
    live(env)
    revert_plans(env)
    env.fakes.fail_error(
        "ticketctl",
        20,
        "no_such_transition",
        "no way back",
        "transition",
        reason="no_such_transition",
        first=True,
        argv_has=("--dry-run", "--to=To Do"),
    )
    result = restore_direct(env)
    assert result.codes == ("no_such_transition",)
    assert len(writes(env, "update")) == 1  # the assignment was still undone
    ended(env, "failed")


def test_an_if_status_mismatch_at_the_plan_means_someone_moved_it(env: StartEnv) -> None:
    seed_item(env)
    live(env)
    revert_plans(env)
    env.fakes.fail_error(
        "ticketctl",
        20,
        "precondition_failed",
        "moved",
        "transition",
        reason="precondition_failed",
        first=True,
        argv_has=("--dry-run", "--to=To Do"),
    )
    result = restore_direct(env)
    assert result.codes == ("status_moved",)


@pytest.mark.parametrize(
    ("exit_code", "code", "extra"),
    [
        (11, "vetoed", {}),
        (12, "rejected", {}),
        (21, "ambiguous_transition", {}),
        (22, "invalid_request", {"reason": "invalid_value"}),
    ],
)
def test_any_other_lower_failure_of_a_step_is_step_failed(
    env: StartEnv, exit_code: int, code: str, extra: dict[str, Any]
) -> None:
    seed_item(env, intent={"assign": False, "sprint_id": None})
    live(env)
    revert_plans(env)
    env.fakes.fail_error(
        "ticketctl",
        exit_code,
        code,
        "no",
        "transition",
        first=True,
        argv_has=("--dry-run", "--to=To Do"),
        **extra,
    )
    result = restore_direct(env)
    assert result.codes == ("step_failed",) and result.state == "failed"
    ended(env, "failed")


def test_an_unknown_outcome_is_resent_once_with_the_same_plan(env: StartEnv) -> None:
    seed_item(env, intent={"assign": False, "sprint_id": None})
    live(env)
    env.fakes.fail_error(
        "ticketctl",
        12,
        "outcome_unknown",
        "dropped",
        "transition",
        argv_has=("--yes", "--to=To Do"),
        nth=1,
        outcome_unknown=True,
        retryable=True,
        details={"attempt_id": "a" * 26},
    )
    revert_plans(env, first=False)
    result = restore_direct(env)
    assert result.state == "done"
    sent = writes(env, "transition")
    assert len(sent) == 2 and sent[0].argv == sent[1].argv
    assert [r["result"] for r in restore_records(env)] == [
        "attempted",
        "unknown",
        "attempted",
        "ok",
    ]


def test_an_unknown_outcome_twice_defers(env: StartEnv) -> None:
    seed_item(env, intent={"assign": False, "sprint_id": None})
    live(env)
    revert_plans(env)
    env.fakes.fail_error(
        "ticketctl",
        12,
        "outcome_unknown",
        "dropped",
        "transition",
        argv_has=("--yes", "--to=To Do"),
        first=True,
        outcome_unknown=True,
        retryable=True,
        details={"attempt_id": "a" * 26},
    )
    assert restore_direct(env).state == "deferred"
    untouched(env)


def test_a_stale_plan_is_planned_again_once(env: StartEnv) -> None:
    seed_item(env, intent={"assign": False, "sprint_id": None})
    live(env)
    env.fakes.fail_error(
        "ticketctl",
        20,
        "stale_ticket",
        "stale",
        "transition",
        reason="stale_ticket",
        argv_has=("--yes", "--to=To Do"),
        nth=1,
    )
    revert_plans(env, first=False)
    assert restore_direct(env).state == "done"
    assert len(writes(env, "transition")) == 2
    assert len([c for c in env.calls("ticketctl", "transition") if "--dry-run" in c.argv]) == 2


def test_a_stale_plan_twice_is_a_flagged_step(env: StartEnv) -> None:
    seed_item(env, intent={"assign": False, "sprint_id": None})
    live(env)
    revert_plans(env)
    env.fakes.fail_error(
        "ticketctl",
        20,
        "stale_ticket",
        "stale",
        "transition",
        reason="stale_ticket",
        argv_has=("--yes", "--to=To Do"),
        first=True,
    )
    assert restore_direct(env).codes == ("step_failed",)


def test_a_partial_revert_is_flagged_not_retried(env: StartEnv) -> None:
    seed_item(env, intent={"assign": False, "sprint_id": None})
    live(env)
    revert_plans(env)
    env.fakes.fail_error(
        "ticketctl",
        12,
        "partial",
        "half",
        "transition",
        argv_has=("--yes", "--to=To Do"),
        first=True,
        details={"result": {}},
        validate=False,
    )
    result = restore_direct(env)
    assert result.codes == ("step_failed",) and len(writes(env, "transition")) == 1
    assert [r["result"] for r in restore_records(env)] == ["attempted", "partial"]


def test_restore_on_failure_false_only_ends_the_item(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path, extra="restore_on_failure: false\n")
    seed_item(env, intent={"assign": True, "sprint_id": 7})
    live(env, sprints=[sprint(7)])
    revert_plans(env)
    assert restore_direct(env).state == "done"
    assert env.calls("ticketctl") == []
    ended(env, "done")


def test_a_repository_override_of_restore_on_failure_wins(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    extra = "repos:\n  host.example/org/repo:\n    restore_on_failure: false\n"
    env = make_env(monkeypatch, fakes, tmp_path, extra=extra)
    seed_item(env)
    live(env)
    revert_plans(env)
    assert restore_direct(env).state == "done"
    assert env.calls("ticketctl") == []


def test_a_board_that_left_the_config_is_flagged_and_the_ticket_untouched(
    env: StartEnv,
) -> None:
    seed_item(env, board="gone")
    live(env)
    revert_plans(env)
    result = restore_direct(env)
    assert result.codes == ("step_failed",) and env.calls("ticketctl") == []


# --- the claim release and the record -----------------------------------------------------------


def test_a_failed_release_keeps_the_claim_recorded_for_the_sweep(env: StartEnv) -> None:
    seed_item(env, started_status=None, intent={"assign": False, "sprint_id": None})
    env.fakes.fail_error("ticket-queue", 12, "lower_failed", "down", "release", first=True)
    env.fakes.fail_error("ticket-queue", 12, "lower_failed", "down", "claims", first=True)
    result = restore_direct(env)
    assert result.state == "done" and result.claim_released is False
    row = env.row()
    assert row is not None and row["phase"] == "failed" and row["cleanup_claim"] == "held"
    assert row["claim"] is not None and row["restore_state"] == "done"


def test_a_plain_release_for_a_crash_of_our_own(env: StartEnv) -> None:
    seed_item(env, started_status=None, intent={"assign": False, "sprint_id": None})
    restore_direct(env, release=ReleaseMode.PLAIN)
    assert len(released(env)) == 1 and "--failed" not in released(env)[0].argv


def test_open_start_records_of_the_item_are_resolved(env: StartEnv) -> None:
    from tests.storefix import add_pending

    seed_item(env, started_status=None, intent={"assign": False, "sprint_id": None})
    add_pending(env.store, WORK_ID, "pd-aaaaaaaa", action="start", event=None, rule=None)
    add_pending(env.store, WORK_ID, "pd-bbbbbbbb", action="start", status="confirmed")
    add_pending(env.store, WORK_ID, "pd-cccccccc", action="transition")
    env.store.conn.commit()
    restore_direct(env)
    status = {p["id"]: p["status"] for p in env.pending()}
    assert status == {"pd-aaaaaaaa": "rejected", "pd-bbbbbbbb": "confirmed", "pd-cccccccc": "open"}


def test_the_hook_payload_fits_its_schema_and_carries_the_reason(env: StartEnv) -> None:
    seed_item(env, started_status=None, intent={"assign": False, "sprint_id": None})
    restore_direct(env, cause="partial", error={"reason": "partial_write", "code": "lower_failed"})
    ((hook, payload),) = env.outbox()
    assert hook == "post-start-failed"
    validate_against("hooks/post-start-failed.json", payload)
    assert payload["reason"] == "partial_write" and payload["dedupe_key"].startswith(WORK_ID)
    assert payload["actor"] == "auto:sync"


def test_a_hostile_lower_reason_never_reaches_the_hook_or_the_log(env: StartEnv) -> None:
    seed_item(env, started_status=None, intent={"assign": False, "sprint_id": None})
    evil = "x\n; rm -rf /<script>"
    restore_direct(env, error={"reason": evil, "code": "lower_failed", "message": evil})
    ((_, payload),) = env.outbox()
    assert payload["reason"] is None
    text = (env.state_dir / "log.jsonl").read_text(encoding="utf-8") + json.dumps(payload)
    assert "rm -rf" not in text


# --- idempotence and the contract of the caller -------------------------------------------------


def test_a_second_call_after_the_first_finished_changes_nothing(env: StartEnv) -> None:
    seed_item(env, intent={"assign": True, "sprint_id": None})
    live(env)
    revert_plans(env)
    first = restore_direct(env)
    calls = len(env.fakes.calls())
    second = restore_direct(env)
    assert first.state == second.state == "done"
    assert len(env.fakes.calls()) == calls and len(released(env)) == 1
    assert len([p for h, p in env.outbox() if h == "post-start-failed"]) == 1


def test_a_restore_without_the_ticket_lease_is_refused_before_anything_happens(
    env: StartEnv,
) -> None:
    seed_item(env)
    live(env)
    with pytest.raises(StateError):
        restore_direct(env, hold_lease=False)
    assert env.calls("ticketctl") == [] and env.row()["phase"] == "applying"  # type: ignore[index]


def test_a_lease_of_another_ticket_is_refused(env: StartEnv) -> None:
    from ticket_work.claims import Claims
    from ticket_work.config import load_config
    from ticket_work.gateway import Gateway
    from ticket_work.leases import Leases
    from ticket_work.restore import StoreRestorer
    from ticket_work.store import Store

    seed_item(env)
    config = load_config(env.cfg)
    gateway = Gateway.from_config(config.data)
    store = Store.open("t")
    try:
        claims = Claims.from_config(config, gateway, env.state_dir, store.holder, actor="auto:sync")
        restorer = StoreRestorer(
            config=config, gateway=gateway, store=store, claims=claims, state_dir=env.state_dir
        )
        lease = Leases(store).acquire("ticket", "main:OTHER-1", timeout=1)
        try:
            request = RestoreRequest(
                WORK_ID, "repair", {}, ReleaseMode.PLAIN, "auto:sync", (), lease=lease
            )
            with pytest.raises(StateError):
                restorer.restore(request)
        finally:
            lease.release()
    finally:
        store.close()


@pytest.mark.parametrize("phase", ["pending", "working", "in_review", "merged", "stopped"])
def test_a_phase_that_is_not_restored_is_refused(env: StartEnv, phase: str) -> None:
    seed_item(env, phase=phase)
    live(env)
    with pytest.raises(StateError):
        restore_direct(env)
    assert env.calls("ticketctl") == [] and released(env) == []


def test_a_missing_item_is_refused(env: StartEnv) -> None:
    with pytest.raises(StateError):
        restore_direct(env)


def test_an_item_in_starting_is_restored_by_the_job_command(env: StartEnv) -> None:
    seed_item(env, phase="starting", intent={"assign": False, "sprint_id": None})
    live(env)
    revert_plans(env)
    assert restore_direct(env).state == "done"
    ended(env, "done")


# --- hostile ticket data ------------------------------------------------------------------------


def test_a_status_name_that_looks_like_a_flag_is_one_argument(env: StartEnv) -> None:
    hostile = "--yes --override-escalation"
    seed_item(env, intent={"assign": False, "sprint_id": None}, previous={"status": hostile})
    live(env)
    env.fakes.respond(
        "ticketctl",
        "transition",
        payload=plan_doc(
            "transition", [{"kind": "transition", "transition_id": "11", "to": "x"}], SHA_R
        ),
        argv_has=("--dry-run", f"--to={hostile}"),
        first=True,
    )
    env.fakes.respond(
        "ticketctl", "transition", sample="transition/ok", argv_has=("--yes",), first=True
    )
    assert restore_direct(env).state == "done"
    sent = writes(env, "transition")[0].argv
    assert f"--to={hostile}" in sent and "--override-escalation" not in sent


def test_a_hostile_live_status_is_neither_echoed_nor_reverted(env: StartEnv) -> None:
    seed_item(env)
    live(env, status="Done\x1b[31m\n--yes")
    revert_plans(env)
    result = restore_direct(env)
    assert result.codes == ("status_moved",)
    text = json.dumps(attention(env)) + json.dumps(env.outbox())
    assert "\x1b" not in text and "Done" not in text


# --- jobs (step 0) ------------------------------------------------------------------------------


def job_doc(
    *, status: str = "queued", labels: list[str] | None = None, job_id: str = "jb-aaaaaa22"
) -> dict[str, Any]:
    job = sample("jobsctl/show/held")
    job.update(
        {
            "id": job_id,
            "status": status,
            "hold_reason": None,
            "labels": ["owner=ticket-work"] if labels is None else labels,
            "unique_key": f"ticket:{WORK_ID}",
        }
    )
    return job


def show_job(env: StartEnv, job: dict[str, Any]) -> None:
    env.fakes.respond("jobsctl", "show", payload=job, first=True, validate=False)


def cancels(env: StartEnv) -> list[Any]:
    return env.calls("jobsctl", "cancel")


def test_a_queued_job_of_ours_is_canceled_before_the_ticket_is_read(env: StartEnv) -> None:
    seed_item(env, intent={"assign": False, "sprint_id": None})
    live(env)
    revert_plans(env)
    show_job(env, job_doc())
    assert restore_direct(env).state == "done"
    assert len(cancels(env)) == 1 and "jb-aaaaaa22" in cancels(env)[0].argv
    assert "--force" not in cancels(env)[0].argv
    order = [c.command[0] for c in env.fakes.calls() if c.command[0] in ("cancel", "get")]
    assert order == ["cancel", "get"]
    shown = [c for c in env.calls("jobsctl", "show")][0].argv
    assert f"--unique-key=ticket:{WORK_ID}" in shown
    assert [r["result"] for r in restore_records(env)][:2] == ["attempted", "ok"]


def test_a_stored_job_id_is_read_by_id(env: StartEnv) -> None:
    seed_item(
        env, phase="starting", job={"id": "jb-aaaaaa22", "status": "queued", "foreground": False}
    )
    live(env)
    revert_plans(env)
    show_job(env, job_doc())
    assert restore_direct(env).state == "done"
    assert "jb-aaaaaa22" in env.calls("jobsctl", "show")[0].argv
    assert not any(a.startswith("--unique-key") for a in env.calls("jobsctl", "show")[0].argv)


@pytest.mark.parametrize(
    "job",
    [
        job_doc(status="canceled"),
        job_doc(status="failed"),
        job_doc(status="done"),
        job_doc(labels=["owner=somebody-else"]),
        job_doc(labels=[]),
    ],
    ids=["canceled", "failed", "done", "foreign", "unlabeled"],
)
def test_a_job_that_is_over_or_not_ours_is_not_canceled(env: StartEnv, job: dict[str, Any]) -> None:
    seed_item(env, intent={"assign": False, "sprint_id": None})
    live(env)
    revert_plans(env)
    show_job(env, job)
    assert restore_direct(env).state == "done"
    assert cancels(env) == []


def test_the_job_that_runs_the_restore_is_never_canceled(env: StartEnv) -> None:
    seed_item(env, phase="starting", intent={"assign": False, "sprint_id": None})
    live(env)
    revert_plans(env)
    show_job(env, job_doc(status="running"))
    assert restore_direct(env, own_job_id="jb-aaaaaa22").state == "done"
    assert cancels(env) == []


def test_a_running_job_that_refuses_the_cancel_defers_everything(env: StartEnv) -> None:
    seed_item(env, intent={"assign": False, "sprint_id": None})
    live(env)
    revert_plans(env)
    show_job(env, job_doc(status="running"))
    env.fakes.fail_error(
        "jobsctl", 20, "refused", "a runner is active", "cancel", reason="live", first=True
    )
    assert restore_direct(env).state == "deferred"
    assert env.calls("ticketctl", "get") == []  # the ticket was not even read
    untouched(env)


def test_a_cancel_that_lists_a_refusal_defers(env: StartEnv) -> None:
    seed_item(env, intent={"assign": False, "sprint_id": None})
    live(env)
    show_job(env, job_doc(status="running"))
    answer = {
        "changed": False,
        "dry_run": False,
        "jobs": [],
        "refused": [{"job_id": "jb-aaaaaa22", "reason": "live"}],
    }
    env.fakes.respond("jobsctl", "cancel", payload=answer, first=True)
    assert restore_direct(env).state == "deferred"
    untouched(env)


@pytest.mark.parametrize("bad_id", ["--force", "jb-AAAAAAAA", "jb-aaaaaa2", "jb-aaaaaa22 --all"])
def test_a_job_id_that_is_not_an_id_is_never_passed_on(env: StartEnv, bad_id: str) -> None:
    seed_item(env, intent={"assign": False, "sprint_id": None})
    live(env)
    show_job(env, job_doc(job_id=bad_id))
    assert restore_direct(env).state == "deferred"
    assert cancels(env) == []
    untouched(env)


def test_a_job_lookup_that_fails_defers(env: StartEnv) -> None:
    seed_item(env, intent={"assign": False, "sprint_id": None})
    live(env)
    env.fakes.fail_error("jobsctl", 12, "version_skew", "old", "show", first=True)
    assert restore_direct(env).state == "deferred"
    untouched(env)


def test_without_jobsctl_no_job_is_looked_up(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path, extra="jobs:\n  enabled: false\n")
    seed_item(env, intent={"assign": False, "sprint_id": None})
    live(env)
    revert_plans(env)
    assert restore_direct(env).state == "done"
    assert env.calls("jobsctl") == []


# --- through start's failure paths --------------------------------------------------------------


def sprint_env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    env = make_env(monkeypatch, fakes, tmp_path, started=SPRINT_STARTED)
    env.prime(sprint=True)
    return env


def test_an_unknown_outcome_that_landed_is_restored_and_exits_12(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime()
    unknown_outcome(env.fakes, "transition")
    live(env, assignee=ME)
    revert_plans(env)
    code, out = env.start(capsys, f"main:{KEY}")
    golden("restore_real_done", out)
    assert code == 12 and error_of(out)["details"]["restore"] == "done"
    row = ended(env, "done", hook=False)
    assert row["started_status"] == "In Progress"  # the write-ahead data stays for display
    assert len(writes(env, "update")) == 1
    transition = [c for c in writes(env, "transition") if "--to=To Do" in c.argv]
    assert len(transition) == 1
    assert len(released(env)) == 1 and "--failed" not in released(env)[0].argv  # retryable: plain


def test_an_unknown_outcome_that_never_landed_is_only_closed(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime()
    unknown_outcome(env.fakes, "transition")
    live(env, status="To Do", assignee=None)
    revert_plans(env)
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 12 and error_of(out)["details"]["restore"] == "done"
    assert [c for c in writes(env, "transition") if "--to=To Do" in c.argv] == []
    ended(env, "done", hook=False)


def test_an_unknown_outcome_with_a_ticket_someone_else_moved_is_flagged(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime()
    unknown_outcome(env.fakes, "transition")
    live(env, status="Blocked", assignee=OTHER)
    revert_plans(env)
    code, out = env.start(capsys, f"main:{KEY}")
    golden("restore_real_failed", out)
    assert code == 12 and error_of(out)["details"]["restore"] == "failed"
    ended(env, "failed", hook=False)
    assert attention(env)[0]["detail"] == {"code": "status_moved"}


def test_an_unknown_outcome_that_cannot_be_compared_leaves_the_item_for_repair(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime()
    unknown_outcome(env.fakes, "transition")
    live(env)
    env.fakes.fail_error(
        "ticketctl",
        12,
        "timeout",
        "slow",
        "get",
        first=True,
        argv_has=("status,assignee,sprints",),
        retryable=True,
    )
    code, out = env.start(capsys, f"main:{KEY}")
    golden("restore_real_deferred", out)
    assert code == 12 and error_of(out)["details"]["restore"] == "deferred"
    row = env.row()
    assert row is not None and row["phase"] == "applying" and row["cleanup_claim"] == "held"
    assert released(env) == []


def test_a_partial_write_undoes_the_assignment_that_landed(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime()
    partial = {
        **result_doc("transition", result="partial"),
        "steps": [
            {"kind": "assign", "status": "done"},
            {"kind": "transition", "status": "failed", "code": "rejected"},
        ],
    }
    first_write_error(env, 12, "partial", details={"result": partial})
    live(env, status="To Do", assignee=ME)
    revert_plans(env)
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 12 and error_of(out)["details"]["restore"] == "done"
    assert [c for c in writes(env, "transition") if "--to=To Do" in c.argv] == []
    assert len(writes(env, "update")) == 1
    ended(env, "done", hook=False)
    assert len(released(env)) == 1 and "--failed" in released(env)[0].argv  # permanent


def test_a_job_key_clash_after_both_writes_undoes_status_assignment_and_sprint(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from tests.startfix import add_answer, job_for

    env = sprint_env(monkeypatch, fakes, tmp_path)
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
    env.fakes.respond("jobsctl", "add", payload=add_answer(other, created=False), nth=2)
    live(env, sprints=[sprint(7)])
    revert_plans(env)
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 20 and error_of(out)["reason"] == "job_key_taken"
    assert error_of(out)["details"]["restore"] == "done"
    assert len(writes(env, "update")) == 1 and len(writes(env, "sprint", "remove")) == 1
    ended(env, "done", hook=False)
    assert len(released(env)) == 1 and "--failed" in released(env)[0].argv
    assert cancels(env) == []  # the clashing job has no owner label: not ours to cancel


def test_a_failed_add_after_a_landed_write_is_restored(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime()
    env.fakes.fail_exit(
        "jobsctl",
        12,
        "add",
        nth=2,
        stdout=json.dumps({"error": {"code": "version_skew", "message": "x", "reason": None}}),
    )
    live(env)
    revert_plans(env)
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 12 and error_of(out)["details"]["restore"] == "done"
    assert len(writes(env, "update")) == 1
    ended(env, "done", hook=False)


def test_an_add_whose_outcome_is_unknown_cancels_the_job_that_may_exist(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime()
    env.fakes.fail_exit(
        "jobsctl",
        12,
        "add",
        nth=2,
        stdout=json.dumps({"error": {"code": "cancel_pending", "message": "x", "reason": None}}),
    )
    live(env)
    revert_plans(env)
    show_job(env, job_doc(status="queued"))
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 12 and error_of(out)["details"]["restore"] == "done"
    assert len(cancels(env)) == 1
    ended(env, "done", hook=False)


def test_the_post_start_failed_hook_is_delivered_with_the_restore_state(
    env: StartEnv, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    env.prime()
    unknown_outcome(env.fakes, "transition")
    live(env, assignee=ME)
    revert_plans(env)
    sink = tmp_path / "hook.json"
    env.extra_args += ["--hook", f"post-start-failed=/bin/cat > {sink}"]
    code, _ = env.start(capsys, f"main:{KEY}")
    assert code == 12
    payload = json.loads(sink.read_text(encoding="utf-8"))
    validate_against("hooks/post-start-failed.json", payload)
    assert payload["restore_state"] == "done" and payload["phase"] == "failed"
    assert payload["reason"] == "outcome_unknown" or payload["reason"] is not None
    assert payload["actor"] == "human:t" and "start-by:human:t" not in payload["decision_ids"]


def test_a_restored_item_is_restartable_at_once(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.prime()
    unknown_outcome(env.fakes, "transition")
    live(env, assignee=ME)
    revert_plans(env)
    code, _ = env.start(capsys, f"main:{KEY}")
    assert code == 12
    env.fakes.reset_rules()
    env.prime()
    no_job(env)
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 0 and out["work"]["phase"] == "starting"
    row = env.row()
    assert row is not None and row["restore_state"] == "none"
