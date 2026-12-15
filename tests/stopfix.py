"""Fixtures of the ``stop`` tests: a work item in a given phase, the fakes primed for a clean stop,
and runners for ``stop`` (in process, and as a child process for crash tests)."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.fakes import FakeTools
from tests.helpers import isolated_env
from tests.jobfix import (
    AGENT,
    JOB,
    add_job_item,
    agent_object,
    job_object,
    prime_job,
)
from tests.pendfix import run
from tests.startfix import (
    INSTANCE,
    KEY,
    SHA_T,
    TRANSITION_STEPS,
    WORK_ID,
    StartEnv,
    make_env,
    plan_doc,
    result_doc,
    sample,
)
from ticket_work import workstore

STOPPED_AUTO = "      stopped: {to: To Do, confirm: auto}\n"
STOPPED_ASK = "      stopped: {to: To Do, confirm: ask}\n"
STOPPED_COMMENT = "      stopped: {to: To Do, confirm: auto, comment: true}\n"
STOPPED_FROM = "      stopped: {to: To Do, from: [Blocked], confirm: auto}\n"
SHA_C = "e" * 64
# The test clock is frozen in the past while a child process uses the real clock: a record must
# not expire for the real clock (tests/test_frozen_clock_guard.py).
FAR_EXPIRY = timedelta(days=3650)


def stop_env(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    *,
    rule: str = "",
    phase: str = "starting",
    job_status: str = "queued",
    agent: bool = True,
    job: Any = "queued",
    **columns: Any,
) -> StartEnv:
    """An item that ``start`` left (a queued job, a parked agent) and the answers of a clean stop:
    the job is ``job_status``, the agent is parked, the claim release succeeds."""
    env = make_env(monkeypatch, fakes, tmp_path, board_extra=rule)
    add_job_item(
        env,
        phase=phase,
        job={"id": JOB, "status": job_status, "foreground": False} if job == "queued" else job,
        agent={"id": AGENT, "status": "parked", "needs_attention": None} if agent else None,
        **columns,
    )
    prime_job(env)
    f = env.fakes
    f.respond("jobsctl", "show", payload=job_object(job_status), first=True)
    f.respond("agent-spawn", "show", payload=_show(), first=True)
    return env


def _show(status: str = "parked") -> dict[str, Any]:
    from tests.jobfix import show_doc

    doc = show_doc(status=status)
    doc["agent"] = agent_object(status=status)
    if status == "torn_down":  # what the pinned show.json ties to a torn down agent
        doc["agent"]["torn_down_at"] = "2026-12-07T13:00:00Z"
        doc["session"] = None
        doc["supervisor"] = None
        doc["repo_config_changed"] = None
    return doc


def show_agent_parked(env: StartEnv) -> None:
    env.fakes.respond("agent-spawn", "show", payload=_show(), first=True)


def agent_status(env: StartEnv, status: str) -> None:
    env.fakes.respond("agent-spawn", "show", payload=_show(status), first=True)


def show_agent_exit_10(env: StartEnv) -> None:
    """``agent-spawn show`` for an agent it does not know (exit 10, the pinned error envelope)."""
    env.fakes.fail_error("agent-spawn", 10, "not_found", command="show", first=True)


def job_status(env: StartEnv, status: str, **over: Any) -> None:
    env.fakes.respond("jobsctl", "show", payload=job_object(status, **over), first=True)


def prime_rule(env: StartEnv, *, live: str = "In Progress", comment: bool = False) -> None:
    """The ticket reads ``live``; the ``transition`` plan and write answer as a clean one; the
    comment plan too when ``comment``."""
    from tests.startfix import ticket_doc

    f = env.fakes
    f.respond("ticketctl", "get", payload=ticket_doc(KEY, status=live), first=True)
    f.respond(
        "ticketctl",
        "transition",
        payload=plan_doc("transition", TRANSITION_STEPS, SHA_T),
        argv_has=("--dry-run",),
    )
    f.respond("ticketctl", "transition", payload=result_doc("transition"), argv_has=("--yes",))
    if comment:
        f.respond(
            "ticketctl",
            "comment",
            payload={
                **sample("ticketctl/plan/comment"),
                "plan_sha256": SHA_C,
                "key": KEY,
            },
            argv_has=("--dry-run",),
        )
        f.respond(
            "ticketctl", "comment", payload=sample("ticketctl/comment/ok"), argv_has=("--yes",)
        )


def open_record(env: StartEnv, action: str, *, event: str | None = None, **details: object) -> str:
    with env.store.transaction() as conn:
        return workstore.insert_pending(
            conn,
            WORK_ID,
            action=action,
            actor="human:t",
            summary="a record",
            expires_in=FAR_EXPIRY,  # a child process reads it with the real clock
            plan_sha256={},
            launch_sha256=None,
            details=details,
            event=event,
        )


def stop(
    env: StartEnv,
    capsys: pytest.CaptureFixture[str],
    *args: str,
    actor: str = "human:t",
    key: str = KEY,
) -> tuple[int, dict[str, Any]]:
    return run(env, capsys, "stop", *args, key, actor=actor)


def stop_child(
    env: StartEnv, *args: str, actor: str = "human:t", key: str = KEY, timeout: float = 90
) -> subprocess.CompletedProcess[str]:
    """``stop`` as a child process with the crash fault armed (``fakes.crash``)."""
    child_env = {
        **isolated_env(env.tmp_path),
        "PATH": str(env.fakes.bin),
        "TICKET_WORK_INSTANCE": INSTANCE,
        "PYTHONPATH": str(Path(__file__).resolve().parent.parent / "src"),
        **env.fakes.child_env(),
    }
    return subprocess.run(
        [sys.executable, "-m", "ticket_work", *env.args("stop", *args, key, actor=actor)],
        env=child_env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def cancels(env: StartEnv) -> list[Any]:
    return env.calls("jobsctl", "cancel")


def releases(env: StartEnv) -> list[Any]:
    return env.calls("ticket-queue", "release")


def writes(env: StartEnv) -> list[Any]:
    return [c for c in env.fakes.calls("ticketctl") if "--yes" in c.argv]


def phase(env: StartEnv) -> str:
    row = env.row()
    assert row is not None
    return str(row["phase"])


def events(env: StartEnv) -> list[dict[str, Any]]:
    cur = env.store.conn.execute("SELECT * FROM events WHERE work_id = ?", (WORK_ID,))
    names = [d[0] for d in cur.description]
    return [dict(zip(names, r, strict=True)) for r in cur.fetchall()]


def outbox_hooks(env: StartEnv) -> list[tuple[str, dict[str, Any]]]:
    return env.outbox()


def attention(env: StartEnv) -> list[str]:
    row = env.row()
    assert row is not None
    return [e["reason"] for e in json.loads(row["attention"])]


def stop_api(
    env: StartEnv,
    tty_path: str | None = None,
    *,
    actor: str = "human:t",
    yes: bool = False,
    key: str = KEY,
    **over: Any,
) -> Any:
    """``Stop`` in process as a human at a terminal (``tty_path``), without the CLI's own
    terminal check; returns its ``StartOutput`` or the ``Failure`` it raised (``after_print``
    has run)."""
    from ticket_work.config import load_config
    from ticket_work.confirm import TtyConfirmation
    from ticket_work.gateway import Gateway
    from ticket_work.hooks import Hooks
    from ticket_work.start import Failure, new_services
    from ticket_work.stop import Stop, StopRequest
    from ticket_work.store import Store

    config = load_config(env.cfg)
    gateway = Gateway.from_config(config.data)
    hooks = Hooks(gateway, config.data, cli_hooks=env.hooks, state_dir=env.state_dir)
    store = Store.open(INSTANCE)
    try:
        services = new_services(
            config=config,
            gateway=gateway,
            hooks=hooks,
            actor=actor,
            tty=tty_path is not None,
            state_dir=env.state_dir,
            store=store,
            executable=("/usr/bin/ticket-work",),
        )
        if tty_path is not None:
            services.confirmation = TtyConfirmation(tty_path, None)
        for name, value in over.items():
            setattr(services, name, value)
        try:
            output = Stop(services, StopRequest(key=key, yes=yes)).run()
        except Failure as exc:
            exc.after_print()
            return exc
        output.after_print()
        return output
    finally:
        store.close()
