"""Crash windows of ``confirm``, ``reject`` and the expiry that ``confirm`` performs, as process
tests: the real CLI in a child process killed (SIGKILL) just before or after one call to a
sibling, then the state it left and what the next command does.

Windows that no process test can reach: inside one store transaction (the step-9 record of the
confirmed start, the ending of a record, the supersession of a stale record): SQLite makes each of
them atomic, so a kill leaves the state before or after it, both of which are covered by the
rows below."""

from __future__ import annotations

import json
import signal
from pathlib import Path
from typing import Any

import pytest

from tests.fakes import FakeTools
from tests.pendfix import ask_env, far_expiry, finish, popen, stale_plan
from tests.startfix import KEY, StartEnv

EXPIRED = "2000-01-01T00:00:00Z"


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    return ask_env(monkeypatch, fakes, tmp_path)


def killed(outcome: tuple[int, str, str]) -> None:
    code, out, err = outcome
    assert code == -signal.SIGKILL, (code, err[-500:])
    assert out == "" and "Traceback" not in err


def writes(env: StartEnv) -> list[Any]:
    return [c for c in env.calls("ticketctl", "transition") if "--yes" in c.argv]


def reset(env: StartEnv) -> None:
    env.fakes.reset_rules()
    env.prime(claim_renewed=True)


# --- confirm: before anything is applied ---

BEFORE_APPLY: list[tuple[str, str, str, dict[str, Any]]] = [
    ("before", "ticket-queue", "claim", {"argv_has": ("--renew",)}),
    ("after", "ticket-queue", "claim", {"argv_has": ("--renew",)}),
    ("after", "ticketctl", "get", {"argv_has": ("--fields",)}),
    ("after", "ticketctl", "whoami", {}),
    ("after", "wtctl", "locate", {}),
    ("after", "jobsctl", "add", {"argv_has": ("--dry-run",)}),
    ("after", "jobsctl", "capacity", {}),
    ("after", "ticketctl", "transition", {"argv_has": ("--dry-run",)}),
]


@pytest.mark.parametrize(
    ("when", "tool", "command", "extra"),
    BEFORE_APPLY,
    ids=[f"{w}-{t}-{c}" for w, t, c, _ in BEFORE_APPLY],
)
def test_a_crash_before_the_apply_leaves_the_record_open_and_the_next_confirm_goes_through(
    env: StartEnv, when: str, tool: str, command: str, extra: dict[str, Any]
) -> None:
    pid = _pending(env)
    env.fakes.crash(when, tool, command, first=True, **extra)
    killed(finish(popen(env, "confirm", "--yes", pid)))
    assert [p["status"] for p in env.pending()] == ["open"]
    row = env.row()
    assert row is not None and row["phase"] == "pending" and row["cleanup_claim"] == "held"
    assert writes(env) == [] and env.calls("ticket-queue", "release") == []
    reset(env)
    code, out, err = finish(popen(env, "confirm", "--yes", pid))
    assert code == 0, err
    assert json.loads(out)["pending"]["status"] == "confirmed"
    assert len(writes(env)) == 1


def test_a_crash_in_a_hook_at_confirm_leaves_the_record_open(env: StartEnv) -> None:
    pid = _pending(env)
    env.extra_args += ["--hook", "pre-enqueue=kill -9 $PPID"]
    killed(finish(popen(env, "confirm", "--yes", pid)))
    assert [p["status"] for p in env.pending()] == ["open"] and writes(env) == []
    env.extra_args.clear()
    reset(env)
    assert finish(popen(env, "confirm", "--yes", pid))[0] == 0


# --- confirm: after the write-ahead record ---

PLANNED = {"assign": "planned", "transition": "planned"}
APPLIED = {"assign": "applied", "transition": "applied"}
AFTER_RECORD: list[tuple[str, str, str, dict[str, Any], dict[str, str]]] = [
    ("before", "ticketctl", "transition", {"argv_has": ("--yes",)}, PLANNED),
    ("after", "ticketctl", "transition", {"argv_has": ("--yes",)}, PLANNED),
    ("before", "jobsctl", "add", {"nth": 2}, APPLIED),  # the second add of the confirm
    ("after", "jobsctl", "add", {"nth": 2}, APPLIED),
]


@pytest.mark.parametrize(
    ("when", "tool", "command", "extra", "expected"),
    AFTER_RECORD,
    ids=[f"{w}-{t}-{c}" for w, t, c, _, _ in AFTER_RECORD],
)
def test_a_crash_after_the_record_leaves_an_applying_item_and_a_confirmed_record(
    env: StartEnv,
    when: str,
    tool: str,
    command: str,
    extra: dict[str, Any],
    expected: dict[str, str],
) -> None:
    pid = _pending(env)
    # a rule with ``nth`` counts the calls made after it was added (and must not be put first)
    env.fakes.crash(when, tool, command, first="nth" not in extra, **extra)
    killed(finish(popen(env, "confirm", "--yes", pid)))
    row = env.row()
    assert row is not None and row["phase"] == "applying" and row["cleanup_claim"] == "held"
    assert [p["status"] for p in env.pending()] == ["confirmed"]
    assert json.loads(row["previous"]) == {"status": "To Do", "sprint_ids": []}
    assert json.loads(row["intent"]) == {"assign": True, "sprint_id": None}
    assert row["started_status"] == "In Progress" and row["run_token"] and row["job"] is None
    assert {e["step"]: e["status"] for e in json.loads(row["steps"])} == expected
    assert env.calls("ticket-queue", "release") == []
    # the audit pair of the confirm stays open: it reads as unknown after a minute
    pair = [r["result"] for r in env.audit() if r["action"] == "pending_confirm"]
    assert pair == ["attempted"]
    # the record is resolved, so a second confirm applies nothing; a start waits for the repair
    reset(env)
    code, out, err = finish(popen(env, "confirm", "--yes", pid))
    assert code == 20 and json.loads(out or err)["error"]["reason"] == "not_pending"
    code, out, err = finish(popen(env, "start", "--yes", f"main:{KEY}"))
    body = json.loads(out or err)
    assert code == 20 and body["error"]["reason"] == "already_started"
    assert body["error"]["details"]["hint"] == "sync"


# --- reject and the expiry confirm performs ---


@pytest.mark.parametrize("when", ["before", "after"])
def test_a_crash_around_the_claim_release_of_reject_is_repaired_by_running_it_again(
    env: StartEnv, when: str
) -> None:
    pid = _pending(env)
    env.fakes.crash(when, "ticket-queue", "release", first=True)
    killed(finish(popen(env, "reject", "--yes", pid)))
    assert [p["status"] for p in env.pending()] == ["open"]
    row = env.row()
    assert row is not None and row["phase"] == "pending" and row["cleanup_claim"] == "held"
    pair = [r["result"] for r in env.audit() if r["action"] == "pending_reject"]
    assert pair == ["attempted"]
    reset(env)
    code, out, err = finish(popen(env, "reject", "--yes", pid))
    assert code == 0, err
    assert json.loads(out)["pending"]["status"] == "rejected"
    row = env.row()
    assert row is not None and row["phase"] == "failed" and row["cleanup_claim"] == "released"


@pytest.mark.parametrize("when", ["before", "after"])
def test_a_crash_around_the_release_of_an_expiry_is_repaired_by_running_confirm_again(
    env: StartEnv, when: str
) -> None:
    pid = _pending(env)
    env.store.conn.execute("UPDATE pending SET expires = ? WHERE id = ?", (EXPIRED, pid))
    env.store.conn.commit()
    env.fakes.crash(when, "ticket-queue", "release", first=True)
    killed(finish(popen(env, "confirm", "--yes", pid)))
    assert [p["status"] for p in env.pending()] == ["open"]
    assert env.row()["phase"] == "pending"  # type: ignore[index]
    reset(env)
    code, out, err = finish(popen(env, "confirm", "--yes", pid))
    assert code == 20 and json.loads(out or err)["error"]["reason"] == "expired"
    assert [p["status"] for p in env.pending()] == ["expired"]
    row = env.row()
    assert row is not None and row["phase"] == "failed" and row["cleanup_claim"] == "released"
    assert writes(env) == []


def test_a_crash_just_before_a_stale_plan_is_superseded_leaves_one_open_record(
    env: StartEnv,
) -> None:
    pid = _pending(env)
    stale_plan(env)
    env.extra_args += ["--hook", "pre-transition=kill -9 $PPID"]
    killed(finish(popen(env, "confirm", "--yes", pid)))
    assert [p["status"] for p in env.pending()] == ["open"]
    env.extra_args.clear()
    reset(env)
    stale_plan(env)
    code, out, _ = finish(popen(env, "confirm", "--yes", pid))
    body = json.loads(out)
    assert code == 13 and body["new_pending"]["status"] == "open"
    assert sorted(p["status"] for p in env.pending()) == ["open", "rejected"]
    assert writes(env) == []


def _pending(env: StartEnv) -> str:
    """A pending start made in this process (a cron start), with an expiry no clock reaches."""
    import contextlib
    import io

    from ticket_work.cli import main

    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        code = main(env.args("start", f"main:{KEY}", actor="auto:cron"))
    assert code == 13, out.getvalue()
    pid = json.loads(out.getvalue())["pending"]["id"]
    far_expiry(env, pid)
    return str(pid)
