"""The foreground path of a human start without jobsctl, and the jobsctl dry-run pre-check (#29).

The foreground runner is the seam of the job command (#30): these tests give ``Start`` a recording
runner and check what ``start`` does around it (the marker, the lease, the outbox, the exit
codes) and what it refuses before any ticket write."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from tests.autofix import capacity, claims, released, run_auto
from tests.fakes import FakeTools
from tests.startfix import (
    KEY,
    WORK_ID,
    StartEnv,
    add_answer,
    job_for,
    make_env,
)
from ticket_work import outbox
from ticket_work.cli import main
from ticket_work.config import ConfigError
from ticket_work.leases import Lease, Leases
from ticket_work.statedir import StateError
from ticket_work.store import Store

FOREGROUND = "jobs:\n  enabled: false\n"
MISSING_JOBSCTL = "tools:\n  jobsctl: /no/such/dir/jobsctl\n"


class Runner:
    """A foreground runner that records the state it finds and answers with ``code``."""

    def __init__(self, code: Any = 0, *, raises: BaseException | None = None) -> None:
        self.code = code
        self.raises = raises
        self.seen: dict[str, Any] = {}

    def run(self, work_id: str) -> int:
        store = Store.open("t")
        try:
            self.seen["work_id"] = work_id
            self.seen["row"] = store.conn.execute(
                "SELECT phase, job, claim, cleanup_claim FROM work_items WHERE id = ?", (work_id,)
            ).fetchone()
            self.seen["lease_free"] = Leases(store).info("ticket", work_id) is None
            self.seen["outbox"] = store.conn.execute("SELECT count(*) FROM outbox").fetchone()[0]
        finally:
            store.close()
        if self.raises is not None:
            raise self.raises
        return self.code


def foreground_env(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path, runner: Runner | None
) -> StartEnv:
    env = make_env(monkeypatch, fakes, tmp_path, extra=FOREGROUND)
    env.prime()
    if runner is not None:
        env.customize(monkeypatch, foreground=runner)
    return env


def error_of(out: dict[str, Any]) -> dict[str, Any]:
    return out["error"]


def ticket_writes(env: StartEnv) -> list[Any]:
    return [
        c
        for c in env.fakes.calls("ticketctl")
        if c.command[0] in ("transition", "sprint", "assign", "comment") and "--yes" in c.argv
    ]


def real_adds(env: StartEnv) -> list[Any]:
    return [c for c in env.calls("jobsctl", "add") if "--dry-run" not in c.argv]


def assert_left_for_sync(env: StartEnv) -> None:
    """The item is `starting` with its foreground marker, the claim is held, no lease is held."""
    row = env.row()
    assert row is not None and row["phase"] == "starting"
    assert json.loads(row["job"])["foreground"] is True
    assert row["cleanup_claim"] == "held" and released(env) == []
    assert Leases(env.store).info("ticket", WORK_ID) is None


# --- the foreground path ------------------------------------------------------------------------


@pytest.mark.parametrize("code", [0, 1, 2, 10, 11, 12, 13, 14, 15, 16, 17, 18, 20, 130, 143, 255])
def test_a_foreground_start_exits_with_the_exit_code_of_the_job(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    code: int,
) -> None:
    runner = Runner(code)
    env = foreground_env(monkeypatch, fakes, tmp_path, runner)
    got, out = env.start(capsys, f"main:{KEY}")
    assert got == code
    assert out["job"] == {"id": None, "foreground": True, "exit_code": code}
    assert out["work"]["phase"] == "starting" and out["pending"] is None
    assert real_adds(env) == []


def test_the_item_is_stored_with_the_marker_and_nothing_is_held_across_the_run(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    runner = Runner(0)
    env = foreground_env(monkeypatch, fakes, tmp_path, runner)
    code, _ = env.start(capsys, f"main:{KEY}")
    assert code == 0
    phase, job_text, claim, cleanup = runner.seen["row"]
    job = json.loads(job_text)
    assert phase == "starting" and runner.seen["lease_free"] is True
    assert job["id"] is None and job["foreground"] is True
    assert job["pid"] == os.getpid() and isinstance(job["pid_start"], str)
    assert cleanup == "held" and claim is not None  # the claim stays held, the lease does not
    assert runner.seen["work_id"] == WORK_ID
    # the lease is free afterwards too
    assert Leases(env.store).info("ticket", WORK_ID) is None


def test_the_outbox_is_delivered_before_the_run_not_after_it(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    runner = Runner(0)
    env = foreground_env(monkeypatch, fakes, tmp_path, runner)
    check = Runner(0)
    env.customize(monkeypatch, foreground=check)
    code, _ = env.start(capsys, f"main:{KEY}")
    assert code == 0 and check.seen["outbox"] == 0


@pytest.mark.parametrize("bad", [-1, 256, 1000, True, None, "0", 1.5])
def test_an_exit_code_that_is_not_a_process_exit_status_is_an_internal_error(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    bad: Any,
) -> None:
    env = foreground_env(monkeypatch, fakes, tmp_path, Runner(bad))
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 1 and error_of(out)["reason"] == "foreground_exit"
    assert_left_for_sync(env)


def test_a_failure_of_the_job_command_is_printed_as_its_envelope(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from ticket_work.start import Failure

    failure = Failure.own(20, "refused", "not the current job", reason="not_current_job")
    env = foreground_env(monkeypatch, fakes, tmp_path, Runner(raises=failure))
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 20 and error_of(out)["reason"] == "not_current_job"
    assert_left_for_sync(env)


def test_an_interrupt_of_the_foreground_run_is_exit_130_with_the_result_printed(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = foreground_env(monkeypatch, fakes, tmp_path, Runner(raises=KeyboardInterrupt()))
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 130 and out["job"] == {"id": None, "foreground": True, "exit_code": 130}


def test_an_unexpected_exception_of_the_runner_is_an_internal_error_without_its_text(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret = "ticket text \x1b[31m with an escape"
    env = foreground_env(monkeypatch, fakes, tmp_path, Runner(raises=RuntimeError(secret)))
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 1 and error_of(out)["reason"] == "foreground_failed"
    assert "escape" not in json.dumps(out)
    assert_left_for_sync(env)


def test_a_store_error_of_the_runner_keeps_its_own_exit(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = foreground_env(monkeypatch, fakes, tmp_path, Runner(raises=StateError("busy", "x")))
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 20 and error_of(out)["reason"] == "busy"
    assert_left_for_sync(env)


def test_a_config_error_of_the_runner_keeps_its_own_exit(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = foreground_env(monkeypatch, fakes, tmp_path, Runner(raises=ConfigError("bad config")))
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 2 and error_of(out)["reason"] == "invalid_config"
    assert_left_for_sync(env)


@pytest.mark.parametrize("bad_exit", [0, 256])
def test_a_runner_error_with_no_valid_exit_status_is_an_internal_error(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    bad_exit: int,
) -> None:
    from ticket_work.start import Failure

    failure = Failure.own(bad_exit, "refused", "odd", reason="odd")
    env = foreground_env(monkeypatch, fakes, tmp_path, Runner(raises=failure))
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 1 and error_of(out)["reason"] == "foreground_exit"
    assert_left_for_sync(env)


@pytest.mark.parametrize("status", [143, 0])
def test_a_system_exit_of_the_runner_escapes_and_leaves_the_marker_for_sync(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    status: int,
) -> None:
    env = foreground_env(monkeypatch, fakes, tmp_path, Runner(raises=SystemExit(status)))
    with pytest.raises(SystemExit) as caught:
        main(env.args("start", f"main:{KEY}", actor="human:t"))
    assert caught.value.code == status
    assert_left_for_sync(env)


def test_a_failure_to_deliver_the_outbox_before_the_run_is_an_internal_error_without_its_text(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    runner = Runner(0)
    env = foreground_env(monkeypatch, fakes, tmp_path, runner)

    def deliver(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("ticket text \x1b[31m with an escape")

    monkeypatch.setattr(outbox, "deliver", deliver)
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 1 and error_of(out)["reason"] == "foreground_failed"
    assert "escape" not in json.dumps(out) and runner.seen == {}
    assert_left_for_sync(env)


def test_a_failure_to_release_the_lease_before_the_run_is_an_internal_error_without_its_text(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    runner = Runner(0)
    env = foreground_env(monkeypatch, fakes, tmp_path, runner)
    real = Lease.release
    calls: list[int] = []

    def release(self: Lease, *args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        real(self, *args, **kwargs)
        if len(calls) == 1:
            raise RuntimeError("ticket text \x1b[31m with an escape")

    monkeypatch.setattr(Lease, "release", release)
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 1 and error_of(out)["reason"] == "foreground_failed"
    assert "escape" not in json.dumps(out) and runner.seen == {}
    assert_left_for_sync(env)


def test_a_foreground_dry_run_needs_no_runner_when_jobs_are_disabled(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = foreground_env(monkeypatch, fakes, tmp_path, None)
    code, out = env.start(capsys, f"main:{KEY}", "--dry-run")
    assert code == 0 and out["dry_run"] is True
    assert env.row() is None and env.calls("jobsctl") == []


def test_without_a_runner_the_start_refuses_before_any_call(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path, extra=FOREGROUND)
    env.customize(monkeypatch, foreground=None)  # services built by hand have no runner
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 1 and error_of(out)["reason"] == "not_implemented"
    assert error_of(out)["details"] == {"todo": "#30"}
    assert fakes.calls() == []


def test_a_foreground_start_needs_a_human_actor_even_as_a_dry_run(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = foreground_env(monkeypatch, fakes, tmp_path, Runner(0))
    for args in ((f"main:{KEY}",), (f"main:{KEY}", "--dry-run")):
        code, out = env.start(capsys, *args, actor="auto:cron")
        assert code == 2 and error_of(out)["reason"] == "invalid_combination"
    assert fakes.calls() == [] and env.row() is None


def test_a_foreground_dry_run_runs_nothing_and_stores_nothing(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    runner = Runner(14)
    env = foreground_env(monkeypatch, fakes, tmp_path, runner)
    code, out = env.start(capsys, f"main:{KEY}", "--dry-run")
    assert code == 0 and out["dry_run"] is True and runner.seen == {}
    assert env.row() is None and env.calls("jobsctl") == []


def test_start_auto_with_jobs_disabled_is_invalid_combination_before_any_call(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = foreground_env(monkeypatch, fakes, tmp_path, Runner(0))
    code, out = env.start(capsys, "--auto", actor="auto:cron")
    assert code == 2 and error_of(out)["reason"] == "invalid_combination"
    assert fakes.calls() == []


# --- the jobsctl dry-run pre-check --------------------------------------------------------------


def _expected(env: StartEnv) -> Any:
    from tests.test_start_apply import expected_add

    return expected_add(env)


def test_a_job_key_taken_dry_run_changes_no_ticket(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path)
    env.prime()
    foreign = job_for(
        (
            "add",
            "--queue",
            "q",
            "--unique-key",
            f"ticket:{WORK_ID}",
            "--cwd",
            "/x",
            "--label",
            "a=1",
            "--",
            "echo",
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
    assert code == 20 and error_of(out)["reason"] == "job_key_taken"
    assert ticket_writes(env) == [] and real_adds(env) == [] and env.row() is None
    assert len(released(env)) == 1


def test_an_undefined_pass_env_changes_no_ticket(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path)
    env.prime()
    answer = add_answer(None, created=False, dry_run=True)
    answer["warnings"] = [{"code": "pass_env_undefined", "message": "u", "variable": "TOK"}]
    env.fakes.respond("jobsctl", "add", payload=answer, argv_has=("--dry-run",), first=True)
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 12 and error_of(out)["details"]["cause"] == "pass_env_undefined"
    assert ticket_writes(env) == [] and real_adds(env) == [] and env.row() is None


def test_an_existing_job_of_ours_changes_no_ticket(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path)
    env.prime()
    mine = add_answer(job_for(_expected(env)), created=False, dry_run=True)
    env.fakes.respond("jobsctl", "add", payload=mine, argv_has=("--dry-run",), first=True)
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 20 and error_of(out)["reason"] == "already_started"
    assert ticket_writes(env) == [] and real_adds(env) == [] and env.row() is None


def test_the_dry_run_precheck_comes_before_any_ticket_write_in_the_call_order(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path)
    env.prime()
    code, _ = env.start(capsys, f"main:{KEY}")
    assert code == 0
    order = [
        (c.tool, c.command[0], "--dry-run" in c.argv, "--yes" in c.argv) for c in fakes.calls()
    ]
    pre = order.index(("jobsctl", "add", True, False))
    write = order.index(("ticketctl", "transition", False, True))
    assert pre < write


# --- jobsctl missing ----------------------------------------------------------------------------


def test_a_keyed_start_without_jobsctl_is_tool_missing_and_changes_no_ticket(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path, extra=MISSING_JOBSCTL)
    env.prime()
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 12 and error_of(out)["code"] == "tool_missing"
    assert error_of(out)["tool"] == "jobsctl"
    assert ticket_writes(env) == [] and env.row() is None
    assert len(released(env)) == 1 and "--failed" not in released(env)[0]


def test_start_auto_without_jobsctl_is_tool_missing_before_any_claim(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path, extra=MISSING_JOBSCTL)
    env.prime()
    claims(env, KEY)
    fakes.respond("jobsctl", "capacity", payload=capacity(None))  # unreachable: no such binary
    code, out = run_auto(env, capsys)
    assert code == 12 and error_of(out)["code"] == "tool_missing"
    assert error_of(out)["tool"] == "jobsctl"
    assert ticket_writes(env) == [] and env.row() is None
    assert env.calls("ticket-queue", "next") == [] and released(env) == []


def test_a_dry_run_without_jobsctl_is_tool_missing_too(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path, extra=MISSING_JOBSCTL)
    env.prime()
    code, out = env.start(capsys, f"main:{KEY}", "--dry-run")
    assert code == 12 and error_of(out)["code"] == "tool_missing"
    assert env.row() is None and ticket_writes(env) == []


# --- confirm of a pending foreground start ------------------------------------------------------


def test_confirming_a_pending_start_without_jobs_runs_the_foreground_job(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from tests.pendfix import ask_env, confirm, make_pending

    env = ask_env(monkeypatch, fakes, tmp_path, extra=FOREGROUND)
    runner = Runner(14)
    env.customize(monkeypatch, foreground=runner)
    pid = make_pending(env, capsys, actor="human:t")
    code, out = confirm(env, capsys, pid)
    assert code == 14 and out["job"] == {"id": None, "foreground": True, "exit_code": 14}
    assert runner.seen["lease_free"] is True and runner.seen["work_id"] == WORK_ID
    assert real_adds(env) == []
