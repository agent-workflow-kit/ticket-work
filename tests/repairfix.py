"""Fixtures of the Repair step tests: services built the way ``sync`` builds them, a runner, items a
crash leaves behind (``applying``, a dead foreground run, a confirmed launch record with a held
job) and a child process that runs the step with a crash fault armed."""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
from typing import Any

from tests.helpers import isolated_env
from tests.jobfix import AGENT, JOB, agent_result, run_entry, show_doc
from tests.restorefix import REPO, seed_item
from tests.startfix import INSTANCE, WORK_ID, StartEnv, sample
from ticket_work.config import load_config
from ticket_work.gateway import Gateway
from ticket_work.hooks import Hooks
from ticket_work.repair import Repair, RepairReport
from ticket_work.start import Services, new_services
from ticket_work.store import Store

SYNC_ACTOR = "auto:sync"
STARTED_AT = "2026-12-07T10:00:00Z"  # the run start of every seeded item (before the agents)
OLD = "2026-12-07T10:30:00Z"  # an ``updated`` older than ``claim.orphan_after`` (the clock: 12:00)
YOUNG = "2026-12-07T11:55:00Z"  # five minutes before the clock: inside ``claim.orphan_after``


def build(env: StartEnv, **over: Any) -> tuple[Services, Store]:
    config = load_config(env.cfg)
    gateway = Gateway.from_config(config.data)
    hooks = Hooks(gateway, config.data, cli_hooks=[], state_dir=env.state_dir)
    store = Store.open(INSTANCE)
    services = new_services(
        config=config,
        gateway=gateway,
        hooks=hooks,
        actor=SYNC_ACTOR,
        tty=False,
        state_dir=env.state_dir,
        store=store,
        decision_ids=[],
        executable=("/usr/bin/ticket-work",),
    )
    for name, value in over.items():
        setattr(services, name, value)
    return services, store


def run_repair(env: StartEnv, work_id: str | None = None, **over: Any) -> RepairReport:
    services, store = build(env, **over)
    try:
        return Repair(services).run(work_id)
    finally:
        store.close()


def seed_applying(env: StartEnv, **fields: Any) -> None:
    """The item step 9 of the start order leaves: write-ahead data complete, the claim held."""
    fields.setdefault("run_started_at", STARTED_AT)
    fields.setdefault("updated", OLD)
    seed_item(env, **fields)


def no_agent(env: StartEnv) -> None:
    """Adoption finds no agent (the agent state is ``never_ran``)."""
    env.fakes.respond("agent-spawn", "list", payload={"agents": []})


def agent_ran(env: StartEnv) -> None:
    """The stored agent has a run that left the launch phase."""
    outcome = {**agent_result()["run"], "phase": "session"}  # past the launch phase
    env.fakes.respond(
        "agent-spawn",
        "show",
        payload=show_doc(
            runs=[run_entry(outcome)],
            park_reason="done",
            csession_id="cs-abcdefgh",
            attention=None,
        ),
    )


def retried_answer(attempt: int, *, changed: bool = True) -> dict[str, Any]:
    """The answer of ``jobsctl retry`` (``schemas/cli/change.json``)."""
    job = copy.deepcopy(sample("jobsctl/add/default")["job"])
    job.update(
        {"id": JOB, "status": "queued", "attempt": attempt, "unique_key": f"ticket:{WORK_ID}"}
    )
    return {"changed": changed, "dry_run": False, "job": job}


def stored_agent() -> dict[str, Any]:
    return {"id": AGENT, "status": "parked", "needs_attention": None}


def attention_of(env: StartEnv) -> dict[str, Any]:
    row = env.row()
    assert row is not None
    return {e["reason"]: e["detail"] for e in json.loads(row["attention"])}


def meta(env: StartEnv, name: str) -> str | None:
    found = env.store.conn.execute("SELECT value FROM meta WHERE key = ?", (name,)).fetchone()
    return None if found is None else str(found[0])


CHILD_SCRIPT = """
import sys
from datetime import datetime
from ticket_work import durations
from ticket_work.config import load_config
from ticket_work.gateway import Gateway
from ticket_work.hooks import Hooks
from ticket_work.repair import Repair
from ticket_work.start import new_services
from ticket_work.statedir import state_dir_path
from ticket_work.store import Store

{prelude}
durations.now = lambda: datetime.fromisoformat({now!r})
config = load_config({cfg!r})
gateway = Gateway.from_config(config.data)
state_dir = state_dir_path()
store = Store.open({instance!r})
services = new_services(
    config=config,
    gateway=gateway,
    hooks=Hooks(gateway, config.data, cli_hooks=[], state_dir=state_dir),
    actor={actor!r},
    tty=False,
    state_dir=state_dir,
    store=store,
    decision_ids=[],
    executable=("/usr/bin/ticket-work",),
)
Repair(services).run()
print("finished")
"""


def repair_child(
    env: StartEnv, now: str, *, timeout: float = 90, prelude: str = ""
) -> subprocess.CompletedProcess[str]:
    """The Repair step in a child process with the crash fault armed (``env.fakes.crash``) or
    with ``prelude`` (Python source run before the step, to arm a fault inside ticket-work)."""
    script = CHILD_SCRIPT.format(
        now=now, cfg=env.cfg, instance=INSTANCE, actor=SYNC_ACTOR, prelude=prelude
    )
    child_env = {
        **isolated_env(env.tmp_path),
        "PATH": str(env.fakes.bin),
        "TICKET_WORK_INSTANCE": INSTANCE,
        **env.fakes.child_env(),
    }
    return subprocess.run(
        [sys.executable, "-c", script],
        env=child_env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def foreground_marker(pid: int, start: str | None, status: str = "running") -> dict[str, Any]:
    return {"id": None, "status": status, "foreground": True, "pid": pid, "pid_start": start}


def dead_pid() -> int:
    """The PID of a process that has ended and been waited for (no process has it now)."""
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return child.pid


def own_pid_and_start(env: StartEnv) -> tuple[int, str]:
    from ticket_work.leases import ProcessProbe

    pid = os.getpid()
    start = ProcessProbe().start_of(pid)
    assert start is not None
    return pid, start


__all__ = [
    "AGENT",
    "JOB",
    "OLD",
    "REPO",
    "SYNC_ACTOR",
    "WORK_ID",
    "YOUNG",
    "agent_ran",
    "attention_of",
    "build",
    "dead_pid",
    "foreground_marker",
    "meta",
    "no_agent",
    "own_pid_and_start",
    "repair_child",
    "retried_answer",
    "run_repair",
    "seed_applying",
    "stored_agent",
]
