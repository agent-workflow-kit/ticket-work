"""Crash windows of the start order, as process tests: the real CLI in a child process that is
killed (SIGKILL) just before or after one call to a sibling, then the state it left behind and the
next start (the repair of ``applying`` itself belongs to the restore flow, #27, and the Repair step
of ``sync``)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from tests.fakes import FakeTools
from tests.helpers import isolated_env
from tests.startfix import INSTANCE, KEY, WORK_ID, StartEnv, make_env, plan_doc

SPRINT_STARTED = "{to: In Progress, from: [To Do], assign: me, sprint: 7, confirm: auto}"


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    return make_env(monkeypatch, fakes, tmp_path)


def killed(proc: subprocess.CompletedProcess[str]) -> None:
    assert proc.returncode == -signal.SIGKILL, (proc.returncode, proc.stderr[-500:])
    assert proc.stdout == "" and "Traceback" not in proc.stderr


def released(env: StartEnv) -> list[Any]:
    return env.calls("ticket-queue", "release")


# --- crashes before anything is stored: an orphan claim, no work item ----------------------------

BEFORE_STORE = [
    ("before", "ticket-queue", "claim", {}),
    ("after", "ticket-queue", "claim", {}),
    ("after", "ticketctl", "get", {}),
    ("after", "ticketctl", "whoami", {}),
    ("after", "wtctl", "locate", {}),
    ("after", "jobsctl", "add", {"nth": 1}),  # the dry-run of step 5
    ("after", "jobsctl", "capacity", {}),
    ("after", "ticketctl", "transition", {"argv_has": ("--dry-run",)}),  # the plan of step 6
]


@pytest.mark.parametrize(
    ("when", "tool", "command", "extra"),
    BEFORE_STORE,
    ids=[f"{w}-{t}-{c}" for w, t, c, _ in BEFORE_STORE],
)
def test_a_crash_before_the_record_leaves_no_item_and_the_next_start_goes_through(
    env: StartEnv, when: str, tool: str, command: str, extra: dict[str, Any]
) -> None:
    env.prime()
    env.fakes.crash(when, tool, command, first=True, **extra)
    killed(env.child(f"main:{KEY}"))
    assert env.row() is None and env.pending() == []
    assert [c for c in env.calls("ticketctl", "transition") if "--yes" in c.argv] == []
    # the orphan claim is this store's own: the next start finds it renewed and uses it
    env.fakes.reset_rules()
    env.prime(claim_renewed=True)
    proc = env.child(f"main:{KEY}")
    assert proc.returncode == 0, proc.stderr
    row = env.row()
    assert row is not None and row["phase"] == "starting"


# --- crashes after the record: the item stays applying with everything a restore needs ----------

AFTER_RECORD = [
    ("before", "ticketctl", "transition", {"argv_has": ("--yes",)}, "planned"),
    ("after", "ticketctl", "transition", {"argv_has": ("--yes",)}, "planned"),
    ("after", "ticketctl", "sprint add", {"argv_has": ("--yes",)}, "applied"),
    ("before", "jobsctl", "add", {"nth": 2}, "applied"),
    ("after", "jobsctl", "add", {"nth": 2}, "applied"),
]


@pytest.mark.parametrize(
    ("when", "tool", "command", "extra", "step_status"),
    AFTER_RECORD,
    ids=[
        f"{w}-{t}-{c.replace(' ', '_')}-{x.get('nth', 'write')}" for w, t, c, x, _ in AFTER_RECORD
    ],
)
def test_a_crash_after_the_record_leaves_an_applying_item_the_repair_can_restore(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    when: str,
    tool: str,
    command: str,
    extra: dict[str, Any],
    step_status: str,
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path, started=SPRINT_STARTED)
    env.prime(sprint=True)
    fakes.crash(when, tool, command, first=True, **extra)
    killed(env.child(f"main:{KEY}"))
    row = env.row()
    assert row is not None and row["phase"] == "applying" and row["cleanup_claim"] == "held"
    # the write-ahead record: what a restore compares the live ticket with
    assert json.loads(row["previous"]) == {"status": "To Do", "sprint_ids": []}
    assert json.loads(row["intent"]) == {"assign": True, "sprint_id": 7}
    assert row["started_status"] == "In Progress" and row["run_token"] and row["settings"]
    assert json.loads(row["plan_sha256"]).keys() == {"transition", "sprint"}
    assert row["job"] is None and released(env) == []
    statuses = {e["step"]: e["status"] for e in json.loads(row["steps"])}
    assert statuses["transition"] in ("planned", "applied")
    if step_status == "planned":
        assert set(statuses.values()) == {"planned"} or statuses["sprint_add"] == "planned"
    # the next start refuses by phase (the lease of the dead process is taken over, not busy)
    proc = env.child(f"main:{KEY}")
    assert proc.returncode == 20, proc.stderr
    error = json.loads(proc.stdout)["error"]
    assert error["reason"] == "already_started" and error["details"]["hint"] == "sync"
    # a repair (the restore flow's last step) makes the item failed and releases the claim: the
    # start after it is a restart that completes with a new run token
    old_token = row["run_token"]
    env.store.conn.execute(
        "UPDATE work_items SET phase = 'failed', restore_state = 'done', "
        "cleanup_claim = 'released' WHERE id = ?",
        (WORK_ID,),
    )
    fakes.reset_rules()
    env.prime(sprint=True)
    proc = env.child(f"main:{KEY}")
    assert proc.returncode == 0, proc.stderr
    again = env.row()
    assert again is not None and again["phase"] == "starting" and again["run_token"] != old_token


def test_a_crash_inside_the_final_transaction_leaves_applying_not_starting(
    env: StartEnv,
) -> None:
    """The job exists but the item says applying: the store never shows ``starting`` without a
    job id (D-30)."""
    env.prime()
    env.fakes.crash("after", "jobsctl", "add", nth=2, first=True)
    killed(env.child(f"main:{KEY}"))
    row = env.row()
    assert row is not None and row["phase"] == "applying" and row["job"] is None


# --- signals ------------------------------------------------------------------------------------


def wait_for(predicate: Any, seconds: float = 30) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.1)
    return False


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_a_signal_stops_the_sibling_call_that_is_running(
    env: StartEnv, tmp_path: Path, signum: int
) -> None:
    env.prime()
    env.fakes.hang("ticketctl", "get")
    child = subprocess.Popen(
        [sys.executable, "-m", "ticket_work", *env.args("start", f"main:{KEY}")],
        env={
            **isolated_env(tmp_path),
            "PATH": str(env.fakes.bin),
            "TICKET_WORK_INSTANCE": INSTANCE,
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert wait_for(lambda: bool(env.calls("ticketctl", "get")))
        fake_pid = env.calls("ticketctl", "get")[0].pid
        assert alive(fake_pid)
        child.send_signal(signum)
        child.communicate(timeout=60)
    finally:
        if child.poll() is None:
            child.kill()
            child.communicate(timeout=30)
    assert child.returncode == 128 + signum
    assert wait_for(lambda: not alive(fake_pid), 15)
    leases = env.store.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0]
    assert leases == 0  # the lease went with the unwinding


def test_a_signal_stops_a_running_hook_group(env: StartEnv, tmp_path: Path) -> None:
    env.prime()
    pidfile = tmp_path / "hook.pid"
    cmd = f"echo $$ > {pidfile}; exec /bin/sleep 120"
    child = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "ticket_work",
            *env.args("start", f"main:{KEY}"),
            "--hook",
            f"pre-enqueue={cmd}",
        ],
        env={
            **isolated_env(tmp_path),
            "PATH": str(env.fakes.bin),
            "TICKET_WORK_INSTANCE": INSTANCE,
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert wait_for(lambda: pidfile.exists() and pidfile.read_text(encoding="utf-8").strip())
        hook_pid = int(pidfile.read_text(encoding="utf-8").strip())
        assert alive(hook_pid)
        child.send_signal(signal.SIGTERM)
        child.communicate(timeout=60)
    finally:
        if child.poll() is None:
            child.kill()
            child.communicate(timeout=30)
    assert child.returncode == 128 + signal.SIGTERM
    assert wait_for(lambda: not alive(hook_pid), 15)


def test_plan_helper_is_importable() -> None:
    assert plan_doc("transition", [], "a" * 64)["steps"] == []
