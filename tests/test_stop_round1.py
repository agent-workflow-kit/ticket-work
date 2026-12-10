"""Round 1 review of ``stop`` (#32): refusals before writes, the restart that closes the records of
a stop, the guard of a replanned rule write, the signal path (zombie, PID reuse, agent recheck), and
the outcome mapping of ``rulewrite``. Processes a test starts are ended by their exact handle; the
fakes are the only programs on any PATH."""

from __future__ import annotations

import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.fakes import FakeTools
from tests.pendfix import confirm, run
from tests.repairfix import foreground_marker
from tests.startfix import KEY, WORK_ID, StartEnv, plan_doc
from tests.stopfix import (
    STOPPED_ASK,
    STOPPED_AUTO,
    STOPPED_COMMENT,
    STOPPED_FROM,
    agent_status,
    cancels,
    events,
    open_record,
    phase,
    prime_rule,
    releases,
    show_agent_exit_10,
    stop,
    stop_env,
    writes,
)
from ticket_work import stop as stop_module
from ticket_work import workstore
from ticket_work.leases import ProcessProbe

QUIET = "import time; time.sleep(120)"


@pytest.fixture
def children() -> Iterator[list[subprocess.Popen[str]]]:
    started: list[subprocess.Popen[str]] = []
    yield started
    for child in started:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=30)


def spawn(
    children: list[subprocess.Popen[str]], code: str = QUIET, *, reap: bool = True
) -> tuple[subprocess.Popen[str], str]:
    child = subprocess.Popen(
        [sys.executable, "-c", code], stdout=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL
    )
    children.append(child)
    start = ProcessProbe().start_of(child.pid)
    assert start is not None
    if reap:
        threading.Thread(target=child.wait, daemon=True).start()
    return child, start


def rule_env(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    rule: str,
    *,
    live: str = "In Progress",
    comment: bool = False,
    **kw: Any,
) -> StartEnv:
    env = stop_env(monkeypatch, fakes, tmp_path, rule=rule, **kw)
    prime_rule(env, live=live, comment=comment)
    return env


def event_of(env: StartEnv, name: str = "stopped") -> tuple[str, str | None]:
    (found,) = [e for e in events(env) if e["event"] == name]
    return found["outcome"], found["reason"]


# --- 1, 2: refusals come before the first write ------------------------------------------------


def test_an_adopted_agent_is_written_only_after_every_refusal_passed(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from tests.test_stop import adoptable

    env = stop_env(monkeypatch, fakes, tmp_path, agent=False, job_status="running")
    adoptable(env, status="parked")
    code, out = stop(env, capsys)
    assert code == 20 and out["error"]["reason"] == "live"  # the running job refuses
    row = env.row()
    assert row is not None and row["agent"] is None


def test_a_dry_run_does_not_store_an_adopted_agent(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from tests.test_stop import adoptable

    env = stop_env(monkeypatch, fakes, tmp_path, agent=False)
    adoptable(env, status="parked")
    assert stop(env, capsys, "--dry-run")[0] == 0
    row = env.row()
    assert row is not None and row["agent"] is None


# --- 5: restart closes the records of the stop; confirm needs phase stopped --------------------


def test_a_restart_rejects_the_open_record_of_the_stopped_event(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = rule_env(monkeypatch, fakes, tmp_path, STOPPED_ASK)
    code, out = stop(env, capsys)
    assert code == 13
    pid = out["pending"]["id"]
    env.prime()
    code, started = env.start(capsys, f"main:{KEY}")
    assert code == 0, started
    (record,) = [p for p in env.pending() if p["id"] == pid]
    assert record["status"] == "rejected" and '"restarted"' in record["details"]
    assert event_of(env) == ("declined", None)
    code, done = confirm(env, capsys, pid)
    # nothing is left to confirm: the rule of the old stop writes nothing to the live ticket
    assert code != 0 and not [w for w in writes(env) if "--to=To Do" in w.argv]


def test_confirm_of_a_stopped_event_record_needs_the_phase_stopped(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = rule_env(monkeypatch, fakes, tmp_path, STOPPED_ASK, phase="working")
    pid = open_record(env, "transition", event="stopped", event_key="once")
    with env.store.transaction() as conn:
        workstore.set_event(
            conn, WORK_ID, "stopped", "once", outcome="pending", pending_id=pid, rule="stopped"
        )
    code, out = confirm(env, capsys, pid)
    assert code == 20 and out["error"]["reason"] == "not_pending"
    assert writes(env) == [] and phase(env) == "working"


def test_a_second_stop_reports_the_record_that_is_already_pending(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = rule_env(monkeypatch, fakes, tmp_path, STOPPED_ASK)
    pid = open_record(env, "transition", event="stopped", event_key="once")
    with env.store.transaction() as conn:
        workstore.set_event(
            conn, WORK_ID, "stopped", "once", outcome="pending", pending_id=pid, rule="stopped"
        )
    code, out = stop(env, capsys)
    assert code == 13 and out["pending"]["id"] == pid


# --- 4: permanent refusals end the record, transient ones leave it open -------------------------


def stopped_item_with_record(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path, capsys: Any
) -> tuple[StartEnv, str]:
    env = rule_env(monkeypatch, fakes, tmp_path, STOPPED_ASK)
    code, out = stop(env, capsys)
    assert code == 13
    return env, out["pending"]["id"]


def status_of(env: StartEnv, pid: str) -> str:
    return next(p["status"] for p in env.pending() if p["id"] == pid)


@pytest.mark.parametrize("reason", ["no_such_transition", "sprint_closed"])
def test_a_permanent_refusal_at_confirm_ends_the_record_and_the_event(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    reason: str,
) -> None:
    env, pid = stopped_item_with_record(monkeypatch, fakes, tmp_path, capsys)
    env.fakes.fail_error(
        "ticketctl", 20, "refused", command="transition", argv_has=("--yes",), reason=reason,
        first=True, validate=False,
    )  # fmt: skip
    code, out = confirm(env, capsys, pid)
    assert code == 20 and out["error"]["reason"] == reason
    assert status_of(env, pid) == "rejected"
    assert event_of(env) == ("failed", reason)


def test_a_transient_failure_at_confirm_keeps_the_record_open(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env, pid = stopped_item_with_record(monkeypatch, fakes, tmp_path, capsys)
    env.fakes.fail_error(
        "ticketctl", 12, "internal", command="transition", argv_has=("--yes",), first=True,
        validate=False,
    )  # fmt: skip
    code, _ = confirm(env, capsys, pid)
    assert code == 12 and status_of(env, pid) == "open"
    assert event_of(env)[0] == "pending"


def test_a_from_mismatch_of_the_write_rejects_the_record_and_skips_the_event(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env, pid = stopped_item_with_record(monkeypatch, fakes, tmp_path, capsys)
    env.fakes.fail_error(
        "ticketctl", 20, "refused", command="transition", argv_has=("--yes",),
        reason="precondition_failed", first=True, validate=False,
    )  # fmt: skip
    code, _ = confirm(env, capsys, pid)
    assert code == 20 and status_of(env, pid) == "rejected"
    assert event_of(env) == ("skipped", "from_mismatch")


# --- 6: a replanned write re-runs the from guard; the unasked policy -----------------------------


def stale_first_write(env: StartEnv) -> None:
    env.fakes.fail_error(
        "ticketctl", 20, "refused", command="transition", argv_has=("--yes",),
        reason="stale_ticket", first=True, nth=1, validate=False,
    )  # fmt: skip


def test_a_stale_write_whose_from_guard_no_longer_holds_sends_nothing_more(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from tests.startfix import ticket_doc

    env = rule_env(monkeypatch, fakes, tmp_path, STOPPED_FROM, live="Blocked")
    stale_first_write(env)
    env.fakes.respond("ticketctl", "get", payload=ticket_doc(KEY, status="Done"), nth=2, first=True)
    code, out = stop(env, capsys)
    assert code == 0, out
    assert len(writes(env)) == 1  # the stale one: no second write after the status moved to Done
    assert event_of(env) == ("skipped", "from_mismatch")


def changed_plan(env: StartEnv) -> None:
    env.fakes.respond(
        "ticketctl",
        "transition",
        payload=plan_doc(
            "transition", [{"kind": "transition", "transition_id": "9", "to": "To Do"}], "f" * 64
        ),
        argv_has=("--dry-run",),
        nth=2,
        first=True,
    )


def test_a_changed_plan_after_stale_is_applied_when_nobody_was_asked(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = rule_env(monkeypatch, fakes, tmp_path, STOPPED_AUTO)
    stale_first_write(env)
    changed_plan(env)
    code, out = stop(env, capsys)
    assert code == 0, out
    sent = writes(env)
    assert len(sent) == 2 and f"--expect-plan={'f' * 64}" in sent[1].argv
    assert event_of(env) == ("applied", None)


def test_a_changed_plan_after_stale_is_not_applied_after_a_person_confirmed_another(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = rule_env(monkeypatch, fakes, tmp_path, STOPPED_ASK)
    stale_first_write(env)
    changed_plan(env)
    code, out = stop(env, capsys, "--yes")
    assert code != 0 and out["error"]["reason"] == "stale_ticket", out
    assert len(writes(env)) == 1  # only the stale attempt: the changed plan was never sent
    assert event_of(env)[0] == "failed"


def test_a_plan_that_became_empty_after_stale_is_unchanged(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = rule_env(monkeypatch, fakes, tmp_path, STOPPED_AUTO)
    stale_first_write(env)
    env.fakes.respond(
        "ticketctl",
        "transition",
        payload=plan_doc("transition", [], "0" * 64),
        argv_has=("--dry-run",),
        nth=2,
        first=True,
    )
    code, out = stop(env, capsys)
    assert code == 0, out
    assert len(writes(env)) == 1 and event_of(env)[0] == "applied"
    assert {a["status"] for a in out["applied"]} == {"unchanged"}


def test_a_write_that_stays_stale_is_transient(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = rule_env(monkeypatch, fakes, tmp_path, STOPPED_AUTO)
    env.fakes.fail_error(
        "ticketctl", 20, "refused", command="transition", argv_has=("--yes",),
        reason="stale_ticket", first=True, validate=False,
    )  # fmt: skip
    code, out = stop(env, capsys)
    assert code != 0 and out["error"]["reason"] == "stale_ticket" and len(writes(env)) == 2
    assert event_of(env)[0] == "failed" and phase(env) == "stopped"


# --- 12: the outcome mapping of a failed write ----------------------------------------------------


def test_a_precondition_failure_of_the_write_skips_with_from_mismatch(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = rule_env(monkeypatch, fakes, tmp_path, STOPPED_AUTO)
    env.fakes.fail_error(
        "ticketctl", 20, "refused", command="transition", argv_has=("--yes",),
        reason="precondition_failed", first=True, validate=False,
    )  # fmt: skip
    code, _ = stop(env, capsys)
    assert code == 0 and event_of(env) == ("skipped", "from_mismatch")


def test_a_permanent_refusal_keeps_the_lower_exit_and_a_transient_one_is_12(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = rule_env(monkeypatch, fakes, tmp_path, STOPPED_AUTO)
    env.fakes.fail_error(
        "ticketctl", 20, "refused", command="transition", argv_has=("--yes",),
        reason="no_such_transition", first=True, validate=False,
    )  # fmt: skip
    code, out = stop(env, capsys)
    assert code == 20 and out["error"]["reason"] == "no_such_transition"
    assert phase(env) == "stopped" and event_of(env) == ("failed", "no_such_transition")


def test_a_veto_of_ticketctl_is_exit_11_and_the_event_skipped(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = rule_env(monkeypatch, fakes, tmp_path, STOPPED_AUTO)
    env.fakes.fail_error(
        "ticketctl", 11, "hook_vetoed", command="transition", argv_has=("--yes",), first=True,
        validate=False,
    )  # fmt: skip
    code, _ = stop(env, capsys)
    assert code == 11 and event_of(env) == ("skipped", "vetoed")
    assert phase(env) == "stopped"


def test_an_escalation_of_ticketctl_makes_a_pending_record(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = rule_env(monkeypatch, fakes, tmp_path, STOPPED_AUTO)
    env.fakes.fail_error(
        "ticketctl", 13, "escalated", command="transition", argv_has=("--yes",), first=True,
        validate=False,
    )  # fmt: skip
    code, out = stop(env, capsys)
    assert code == 13 and out["pending"]["escalated_by"] == "ticketctl"
    assert event_of(env)[0] == "pending" and phase(env) == "stopped"


def test_an_outcome_that_stays_unknown_is_sent_twice_and_then_transient(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = rule_env(monkeypatch, fakes, tmp_path, STOPPED_AUTO)
    env.fakes.fail_error(
        "ticketctl", 12, "outcome_unknown", command="transition", argv_has=("--yes",), first=True,
        validate=False,
    )  # fmt: skip
    code, out = stop(env, capsys)
    assert code == 12 and len(writes(env)) == 2
    assert event_of(env)[0] == "failed" and phase(env) == "stopped"


# --- 9: a comment that fails after the transition landed ---------------------------------------


def test_a_failed_comment_after_a_landed_transition_reports_what_was_applied(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = rule_env(monkeypatch, fakes, tmp_path, STOPPED_COMMENT, comment=True)
    env.fakes.fail_exit("ticketctl", 12, "comment", argv_has=("--yes",), first=True)
    code, out = stop(env, capsys)
    assert code == 12, out
    applied = out["error"]["details"]["applied"]
    assert [a["step"] for a in applied] == ["assign", "transition"]
    assert phase(env) == "stopped" and event_of(env)[0] == "failed"


# --- 10: a reserved event row is not shown as a pending record -------------------------------


def test_a_reserved_event_row_is_not_shown(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = stop_env(monkeypatch, fakes, tmp_path, phase="stopped")
    with env.store.transaction() as conn:
        workstore.reserve_event(conn, WORK_ID, "stopped", "once")
    code, out = run(env, capsys, "show", KEY)
    assert code == 0, out
    assert out["events"] == []  # no outcome yet: not an outcome, and no pending record
    assert out["pending"] == []


# --- 7, 8, 16: the agent -----------------------------------------------------------------------


def foreground_with_agent(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path, marker: dict[str, Any]
) -> StartEnv:
    return stop_env(monkeypatch, fakes, tmp_path, job=marker)


def test_an_agent_that_appeared_while_the_run_was_ended_refuses_with_live(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    children: list[subprocess.Popen[str]],
) -> None:
    from tests.stopfix import _show  # pyright: ignore[reportPrivateUsage]

    child, start = spawn(children)
    env = foreground_with_agent(monkeypatch, fakes, tmp_path, foreground_marker(child.pid, start))
    fakes.respond("agent-spawn", "show", payload=_show("live"), nth=2, first=True)
    code, out = stop(env, capsys)
    assert code == 20 and out["error"]["reason"] == "live"
    assert out["error"]["details"] == {"agent_status": "live"}
    assert child.wait(timeout=30) == -signal.SIGTERM  # the run was ended
    assert phase(env) == "starting" and releases(env) == []


def test_an_answer_for_another_agent_is_not_trusted(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from tests.jobfix import agent_object
    from tests.stopfix import _show  # pyright: ignore[reportPrivateUsage]

    env = stop_env(monkeypatch, fakes, tmp_path)
    doc = _show()
    doc["agent"] = agent_object(status="parked", agent_id="ag-zzzzzzzz")
    env.fakes.respond("agent-spawn", "show", payload=doc, first=True)
    code, out = stop(env, capsys)
    assert code == 12 and out["error"]["code"] == "lower_failed"
    assert phase(env) == "starting" and cancels(env) == []


def test_a_torn_down_agent_is_not_live(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = stop_env(monkeypatch, fakes, tmp_path)
    agent_status(env, "torn_down")
    code, _ = stop(env, capsys)
    assert code == 0 and phase(env) == "stopped"


def test_an_agent_that_agent_spawn_does_not_know_is_not_live(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = stop_env(monkeypatch, fakes, tmp_path)
    show_agent_exit_10(env)
    code, _ = stop(env, capsys)
    assert code == 0 and phase(env) == "stopped"


def test_an_agent_being_torn_down_is_live_and_the_hint_says_to_wait(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = stop_env(monkeypatch, fakes, tmp_path)
    agent_status(env, "tearing_down")
    code, out = stop(env, capsys)
    assert code == 20 and out["error"]["reason"] == "live"
    assert (
        "torn down" in out["error"]["message"] and "agent-spawn stop" not in out["error"]["message"]
    )


def test_several_agents_for_the_ticket_are_an_ambiguous_refusal(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from tests.jobfix import BRANCH, agent_object
    from tests.startfix import sample

    env = stop_env(monkeypatch, fakes, tmp_path, agent=False)
    agents = [agent_object(agent_id="ag-aaaaaaaa"), agent_object(agent_id="ag-bbbbbbbb")]
    env.fakes.respond("agent-spawn", "list", payload={"agents": agents}, validate=False, first=True)
    env.fakes.respond(
        "wtctl", "show", payload={**sample("wtctl/show/default"), "branch": BRANCH}, first=True
    )
    code, out = stop(env, capsys)
    assert code == 20 and out["error"]["reason"] == "live"
    assert out["error"]["details"] == {"cause": "ambiguous"}
    assert phase(env) == "starting"


# --- 11, 12: the signal path -------------------------------------------------------------------


def wait_for_zombie(pid: int) -> None:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        if text.rpartition(")")[2].split()[0] == "Z":
            return
        time.sleep(0.05)
    raise AssertionError("the child did not become a zombie")


def test_a_zombie_foreground_run_is_gone_and_is_not_waited_for(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    children: list[subprocess.Popen[str]],
) -> None:
    sent: list[int] = []
    monkeypatch.setattr(stop_module, "_send_signal", lambda pid, number: sent.append(pid))
    child, start = spawn(children, "import time; time.sleep(0.3)", reap=False)
    wait_for_zombie(child.pid)  # dead, not reaped: the probe reads no start time for it
    assert ProcessProbe().start_of(child.pid) is None
    env = stop_env(monkeypatch, fakes, tmp_path, job=foreground_marker(child.pid, start))
    began = time.monotonic()
    code, out = stop(env, capsys)
    assert code == 0, out
    assert sent == [] and time.monotonic() - began < 10
    assert phase(env) == "stopped"


def test_the_start_time_is_checked_again_before_the_kill_that_follows_the_term(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    children: list[subprocess.Popen[str]],
) -> None:
    child, start = spawn(children)
    sent: list[int] = []
    monkeypatch.setattr(stop_module, "_send_signal", lambda pid, number: sent.append(number))
    monkeypatch.setattr(stop_module, "TERM_WAIT", 0.0)
    real = ProcessProbe.start_of
    # reads of the child's start time: the first check, the check before SIGTERM, the read after
    # the (zero) wait: all the recorded one; then the PID belongs to another process
    answers = iter([start, start, start])

    def start_of(self: ProcessProbe, pid: int) -> str | None:
        if pid != child.pid:
            return real(self, pid)
        return next(answers, start + "-reused")

    monkeypatch.setattr(ProcessProbe, "start_of", start_of)
    env = stop_env(monkeypatch, fakes, tmp_path, job=foreground_marker(child.pid, start))
    code, out = stop(env, capsys)
    assert code == 0, out
    assert sent == [signal.SIGTERM]  # the reused PID is never sent SIGKILL


def test_a_reused_pid_leaves_no_audit_record_of_a_signal(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    children: list[subprocess.Popen[str]],
) -> None:
    child, start = spawn(children)
    env = stop_env(monkeypatch, fakes, tmp_path, job=foreground_marker(child.pid, start + "-x"))
    code, _ = stop(env, capsys)
    assert code == 0 and child.poll() is None
    assert [r for r in env.audit() if r["action"] == "restore"] == []


# --- 12: step order ------------------------------------------------------------------------------


def test_the_records_are_closed_before_the_job_is_ended_and_the_claim_released(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = stop_env(monkeypatch, fakes, tmp_path)
    open_record(env, "comment", event="pr_merged", event_key="k")
    assert stop(env, capsys)[0] == 0
    order = [r["action"] for r in env.audit() if r["result"] != "attempted"]
    assert order.index("pending_reject") < order.index("restore") < order.index("claim_release")
    (found,) = [r for r in env.pending()]
    assert found["status"] == "rejected"


# --- 12: pending._release_event, repair._cancel_not_ours -----------------------------------------


def test_a_dropped_record_leaves_the_event_row_of_another_record(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
) -> None:
    from ticket_work.pending import PendingEnv, drop_record

    env = stop_env(monkeypatch, fakes, tmp_path)
    mine = open_record(env, "transition", event="pr_opened", event_key="once")
    other = open_record(env, "transition", event="pr_opened", event_key="once")
    with env.store.transaction() as conn:
        workstore.set_event(
            conn,
            WORK_ID,
            "pr_opened",
            "once",
            outcome="pending",
            pending_id=other,
            rule="pr_opened",
        )
    row = workstore.load_pending(env.store.conn, mine)
    assert row is not None
    penv = PendingEnv(env.store, None, env.state_dir, "human:t")
    lease = _lease(env)
    drop_record(penv, lease, row, status="rejected", extra=None)
    lease.release()
    assert event_of(env, "pr_opened") == ("pending", None)  # the other record's row


def test_a_dropped_record_without_an_event_changes_no_event(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
) -> None:
    from ticket_work.pending import PendingEnv, drop_record

    env = stop_env(monkeypatch, fakes, tmp_path)
    mine = open_record(env, "comment", event=None)
    with env.store.transaction() as conn:
        workstore.set_event(
            conn, WORK_ID, "pr_opened", "once", outcome="pending", pending_id=mine, rule="x"
        )
    row = workstore.load_pending(env.store.conn, mine)
    assert row is not None
    penv = PendingEnv(env.store, None, env.state_dir, "human:t")
    lease = _lease(env)
    drop_record(penv, lease, row, status="expired", extra=None)
    lease.release()
    assert event_of(env, "pr_opened") == ("pending", None)


def _lease(env: StartEnv) -> Any:
    from ticket_work.leases import Leases

    return Leases(env.store).acquire("ticket", WORK_ID, timeout=5.0)


def test_repair_cancels_nothing_for_a_record_that_is_not_confirmed(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
) -> None:
    from tests.repairfix import build
    from ticket_work.repair import Repair

    env = stop_env(monkeypatch, fakes, tmp_path)
    pid = open_record(env, "launch", job_id="jb-aaaaaaaa")
    services, store = build(env)
    try:
        repair = Repair(services)
        item = workstore.load_item(store.conn, WORK_ID)
        assert item is not None
        lease = _lease(env)
        repair._cancel_not_ours(item, lease, pid)  # pyright: ignore[reportPrivateUsage]
        lease.release()
        assert repair.report.canceled == [] and repair.report.errors == []
    finally:
        store.close()
    assert cancels(env) == [] and status_of(env, pid) == "open"
