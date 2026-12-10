"""Crash windows of the start order, as process tests: the real CLI in a child process that is
killed (SIGKILL) just before or after one call to a sibling (or by a hook that kills its parent),
then the state it left behind and the next start (the repair of ``applying`` itself belongs to the
restore flow, #27, and the Repair step of ``sync``).

Windows that no process test can reach, and why:

* inside one store transaction (step 9, the record of the intent; the pending record of step 8;
  the final transaction of step 11; ``nothing landed``): SQLite makes each of them atomic, so a
  kill leaves the state before or after it, both of which the rows below cover; the transaction
  itself is covered by the in-process test that faults the outbox write inside it;
* the stale re-plan of the first write and the second dialog: they run only for a human at a
  terminal, which a child process has not; the later-write re-plan (no terminal needed) is
  covered below and the first-write re-plan by the in-process tests of ``test_start_round1``;
* the foreground start (``jobs.enabled: false``): its runner is #30's, so it refuses today."""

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
from tests.storefix import add_item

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
    ("after", "ticketctl", "sprint add", {"argv_has": ("--dry-run",)}),  # the sprint plan
]


@pytest.mark.parametrize(
    ("when", "tool", "command", "extra"),
    BEFORE_STORE,
    ids=[f"{w}-{t}-{c}" for w, t, c, _ in BEFORE_STORE],
)
def test_a_crash_before_the_record_leaves_no_item_and_the_next_start_goes_through(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    when: str,
    tool: str,
    command: str,
    extra: dict[str, Any],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path, started=SPRINT_STARTED)
    env.prime(sprint=True)
    env.fakes.crash(when, tool, command, first=True, **extra)
    killed(env.child(f"main:{KEY}"))
    assert env.row() is None and env.pending() == []
    assert [c for c in env.calls("ticketctl", "transition") if "--yes" in c.argv] == []
    # the orphan claim is this store's own: the next start finds it renewed and uses it
    env.fakes.reset_rules()
    env.prime(sprint=True, claim_renewed=True)
    proc = env.child(f"main:{KEY}")
    assert proc.returncode == 0, proc.stderr
    row = env.row()
    assert row is not None and row["phase"] == "starting"


def test_a_crash_after_sites_resolve_leaves_no_item(env: StartEnv) -> None:
    env.prime()
    answer = {"key": KEY, "rule": "default_site", "site": "main"}
    env.fakes.respond("ticketctl", "sites resolve", payload=answer)
    env.fakes.crash("after", "ticketctl", "sites resolve", first=True)
    killed(env.child(KEY))
    assert env.row() is None and env.calls("ticket-queue", "claim") == []
    env.fakes.reset_rules()
    env.prime()
    env.fakes.respond("ticketctl", "sites resolve", payload=answer)
    assert env.child(KEY).returncode == 0


@pytest.mark.parametrize("hook_name", ["pre-enqueue", "pre-transition"])
def test_a_crash_in_a_step_7_hook_leaves_no_item_and_the_next_start_goes_through(
    env: StartEnv, hook_name: str
) -> None:
    """The hook kills its parent (this process) with nothing stored yet."""
    env.prime()
    env.extra_args += ["--hook", f"{hook_name}=kill -9 $PPID"]
    killed(env.child(f"main:{KEY}"))
    assert env.row() is None and env.pending() == []
    assert [c for c in env.calls("ticketctl", "transition") if "--yes" in c.argv] == []
    env.extra_args.clear()
    env.fakes.reset_rules()
    env.prime(claim_renewed=True)
    proc = env.child(f"main:{KEY}")
    assert proc.returncode == 0, proc.stderr


def test_a_crash_while_a_pending_start_is_announced_keeps_the_record_and_the_row(
    env: StartEnv,
) -> None:
    """The pending record committed; the post-pending delivery kills the process."""
    env.prime()
    env.extra_args += ["--hook", "pre-enqueue=exit 13", "--hook", "post-pending=kill -9 $PPID"]
    proc = env.child(f"main:{KEY}")
    assert proc.returncode == -signal.SIGKILL, (proc.returncode, proc.stderr[-500:])
    row = env.row()
    assert row is not None and row["phase"] == "pending" and row["cleanup_claim"] == "held"
    assert [p["status"] for p in env.pending()] == ["open"]
    rows = env.store.conn.execute("SELECT hook, status, attempts FROM outbox").fetchall()
    assert rows == [("post-pending", "pending", 1)]  # counted before the run, retried later
    assert released(env) == []


# --- crashes after the record: the item stays applying with everything a restore needs ----------

PLANNED = {"assign": "planned", "transition": "planned", "sprint_add": "planned"}
APPLIED = {"assign": "applied", "transition": "applied", "sprint_add": "applied"}
# the step statuses the crash leaves: a status is stored after the answer, so a kill between the
# answer and the store leaves the step planned
AFTER_RECORD: list[tuple[str, str, str, dict[str, Any], dict[str, str]]] = [
    ("before", "ticketctl", "transition", {"argv_has": ("--yes",)}, PLANNED),
    ("after", "ticketctl", "transition", {"argv_has": ("--yes",)}, PLANNED),
    (
        "before",
        "ticketctl",
        "sprint add",
        {"argv_has": ("--yes",)},
        {**APPLIED, "sprint_add": "planned"},
    ),
    (
        "after",
        "ticketctl",
        "sprint add",
        {"argv_has": ("--yes",)},
        {**APPLIED, "sprint_add": "planned"},
    ),
    ("before", "jobsctl", "add", {"nth": 2}, APPLIED),
    ("after", "jobsctl", "add", {"nth": 2}, APPLIED),
]


@pytest.mark.parametrize(
    ("when", "tool", "command", "extra", "expected"),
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
    expected: dict[str, str],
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
    assert {e["step"]: e["status"] for e in json.loads(row["steps"])} == expected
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


def test_a_fault_inside_the_final_transaction_leaves_applying_not_starting(
    env: StartEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The job exists but the item says applying: the store never shows ``starting`` without a
    job id (D-30), and the transaction leaves no event and no outbox row behind."""
    from ticket_work import outbox
    from ticket_work.statedir import StateError

    env.prime()

    def broken(*args: Any, **kwargs: Any) -> None:
        raise StateError("state_io", "the outbox cannot be written")

    monkeypatch.setattr(outbox, "enqueue", broken)
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 1 and out["error"]["reason"] == "state_io"
    row = env.row()
    assert row is not None and row["phase"] == "applying" and row["job"] is None
    assert env.store.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
    assert env.store.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0


def test_a_crash_after_the_job_is_added_leaves_applying_with_no_job_id(env: StartEnv) -> None:
    env.prime()
    env.fakes.crash("after", "jobsctl", "add", nth=2, first=True)
    killed(env.child(f"main:{KEY}"))
    row = env.row()
    assert row is not None and row["phase"] == "applying" and row["job"] is None


def test_a_crash_after_an_unknown_first_answer_leaves_the_step_unknown(env: StartEnv) -> None:
    from tests.test_start_apply import unknown_outcome

    env.prime()
    unknown_outcome(env.fakes, "transition", nth=1)
    env.fakes.crash("before", "ticketctl", "transition", nth=2, argv_has=("--yes",), first=True)
    killed(env.child(f"main:{KEY}"))
    row = env.row()
    assert row is not None and row["phase"] == "applying" and row["cleanup_claim"] == "held"
    assert {e["step"]: e["status"] for e in json.loads(row["steps"])} == {
        "assign": "unknown",
        "transition": "unknown",
    }
    assert row["started_status"] == "In Progress" and released(env) == []


@pytest.mark.parametrize(
    ("tool", "command", "extra"),
    [
        ("ticketctl", "get", {"nth": 2}),  # the read of the re-plan
        ("ticketctl", "sprint add", {"argv_has": ("--dry-run",), "nth": 2}),  # its plan
    ],
)
def test_a_crash_in_the_replan_of_a_later_write_leaves_the_transition_recorded(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    tool: str,
    command: str,
    extra: dict[str, Any],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path, started=SPRINT_STARTED)
    env.prime(sprint=True)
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
    fakes.crash("after", tool, command, first=True, **extra)
    killed(env.child(f"main:{KEY}"))
    row = env.row()
    assert row is not None and row["phase"] == "applying" and row["cleanup_claim"] == "held"
    assert {e["step"]: e["status"] for e in json.loads(row["steps"])} == {
        **APPLIED,
        "sprint_add": "planned",
    }
    assert row["started_status"] == "In Progress"


@pytest.mark.parametrize("phase", ["failed", "stopped"])
def test_a_crash_in_the_restart_of_an_item_leaves_a_new_applying_run(
    env: StartEnv, phase: str
) -> None:
    add_item(
        env.store,
        WORK_ID,
        phase=phase,
        cleanup_claim="released",
        restore_state="done" if phase == "failed" else "none",
        run_token="oldtoken",
    )
    env.prime()
    env.fakes.crash("before", "ticketctl", "transition", argv_has=("--yes",), first=True)
    killed(env.child(f"main:{KEY}"))
    row = env.row()
    assert row is not None and row["phase"] == "applying" and row["cleanup_claim"] == "held"
    assert row["run_token"] not in (None, "oldtoken") and row["restore_state"] == "none"
    assert {e["step"]: e["status"] for e in json.loads(row["steps"])} == {
        "assign": "planned",
        "transition": "planned",
    }
    env.fakes.reset_rules()
    env.prime()
    proc = env.child(f"main:{KEY}")
    assert proc.returncode == 20  # still applying: the repair step owns it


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
    env.fakes.hang("ticketctl", "get")  # first: a fake rule set earlier would answer instead
    env.prime()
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
        running = env.calls("ticketctl", "get")[0]
        fake_pid = running.pid
        # the call is held by the hang rule, not answered: it has no end in the log
        assert running.exit is None and alive(fake_pid)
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
