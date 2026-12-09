"""Fixtures of the restore tests: an ``applying`` item seeded the way step 9 of the start order
leaves it (what a crashed start or a failed apply keeps), live tickets, plans of the revert writes
and a direct call of the restorer with a ticket lease (the way the Repair step calls it)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from tests.startfix import (
    KEY,
    ME,
    SHA_S,
    SHA_T,
    WORK_ID,
    StartEnv,
    plan_doc,
    result_doc,
    ticket_doc,
)
from tests.storefix import add_item
from ticket_work.claims import Claims, ReleaseMode
from ticket_work.config import load_config
from ticket_work.gateway import Gateway
from ticket_work.leases import Leases
from ticket_work.restore import StoreRestorer
from ticket_work.startseams import RestoreRequest, RestoreResult
from ticket_work.store import Store

REPO = "host.example/org/repo"
SHA_R = "d" * 64  # the plan of the status revert
SHA_A = "e" * 64  # the plan of the assignment revert
SHA_P = "f" * 64  # the plan of the sprint revert
FIELDS = "status,assignee,sprints"
OTHER = "acct-9999"


def sprint(sprint_id: int, state: str = "active") -> dict[str, Any]:
    return {
        "id": sprint_id,
        "name": f"Sprint {sprint_id}",
        "state": state,
        "start": "2026-02-16T15:00:00Z",
        "end": "2026-03-02T15:00:00Z",
    }


def seed_item(
    env: StartEnv,
    *,
    phase: str = "applying",
    previous: dict[str, Any] | None = None,
    intent: dict[str, Any] | None = None,
    started_status: str | None = "In Progress",
    job: dict[str, Any] | None = None,
    board: str = "main",
    **fields: Any,
) -> None:
    """The item as step 9 stores it: write-ahead data complete, the claim held, no job."""
    add_item(
        env.store,
        WORK_ID,
        board=board,
        repo=REPO,
        phase=phase,
        previous=json.dumps(previous or {"status": "To Do", "sprint_ids": []}),
        intent=json.dumps(intent or {"assign": True, "sprint_id": None}),
        started_status=started_status,
        job=None if job is None else json.dumps(job),
        steps=json.dumps([{"step": "transition", "status": "applied"}]),
        claim=json.dumps({"holder": env.holder}),
        run_token="tok",
        **fields,
    )
    env.store.conn.commit()


def live(
    env: StartEnv,
    *,
    status: str = "In Progress",
    assignee: str | None = ME,
    sprints: list[dict[str, Any]] | None = None,
    validate: bool = True,
    **over: Any,
) -> None:
    """The ticket the restore reads (the answer of the restore's own ``get``: its ``--fields``
    differ from the start's)."""
    doc = ticket_doc(KEY, status=status, assignee=assignee, sprints=sprints or [], **over)
    env.fakes.respond(
        "ticketctl", "get", payload=doc, argv_has=(FIELDS,), first=True, validate=validate
    )
    env.fakes.respond("ticketctl", "whoami", sample="whoami/provider", first=True)
    no_job(env)


def no_job(env: StartEnv) -> None:
    """``jobsctl show --unique-key`` finds no job."""
    env.fakes.fail_error("jobsctl", 10, "not_found", "no such job", "show", first=True)


def assign_plan(sha: str = SHA_A) -> dict[str, Any]:
    """The dry-run plan of ``update KEY --assign none``: one assign step."""
    doc = plan_doc("update", [{"kind": "assign", "account": "none"}], sha)
    doc["changes"] = [{"name": "assignee", "from": ME, "to": None}]
    return doc


def sprint_add_plan() -> dict[str, Any]:
    """The dry-run plan of ``sprint add KEY --sprint 5`` on a ticket that is in sprint 7."""
    doc = plan_doc("sprint_add", [{"kind": "sprint_add", "sprint": "5"}], SHA_P)
    doc["changes"] = [{"name": "sprints", "from": ["7: Sprint 7"], "to": ["5: Sprint 5"]}]
    return doc


def revert_plans(env: StartEnv, *, first: bool = True) -> None:
    """Dry-run plans and write results of the three reverts (the start's own plans stay)."""
    f = env.fakes
    f.respond(
        "ticketctl",
        "transition",
        payload=plan_doc(
            "transition", [{"kind": "transition", "transition_id": "11", "to": "To Do"}], SHA_R
        ),
        argv_has=("--dry-run", "--to=To Do"),
        first=first,
    )
    f.respond(
        "ticketctl",
        "transition",
        payload=result_doc("transition"),
        argv_has=("--yes", "--to=To Do"),
        first=first,
    )
    f.respond(
        "ticketctl",
        "update",
        payload=assign_plan(),
        argv_has=("--dry-run",),
        first=first,
    )
    f.respond("ticketctl", "update", sample="update/ok", argv_has=("--yes",), first=first)
    f.respond(
        "ticketctl",
        "sprint remove",
        sample="plan/sprint_remove",
        argv_has=("--dry-run",),
        first=first,
    )
    f.respond(
        "ticketctl", "sprint remove", sample="sprint-remove/ok", argv_has=("--yes",), first=first
    )
    f.respond(
        "ticketctl",
        "sprint add",
        payload=sprint_add_plan(),
        argv_has=("--dry-run", "--sprint=5"),
        first=first,
    )
    f.respond(
        "ticketctl",
        "sprint add",
        payload=result_doc("sprint_add"),
        argv_has=("--yes", "--sprint=5"),
        first=first,
    )


def writes(env: StartEnv, *command: str) -> list[Any]:
    """The ``--yes`` calls of ``command`` that carry no start plan (the revert writes)."""
    return [c for c in env.calls("ticketctl", *command) if "--yes" in c.argv]


def tool_calls(env: StartEnv, tool: str) -> list[Any]:
    """Every call of ``tool`` whatever its command (``StartEnv.calls(tool)`` with no command only
    matches a call with an empty command line, so it is always empty)."""
    return env.fakes.calls(tool)


def write_calls(env: StartEnv) -> list[Any]:
    """Every ticket or job write a sibling received: a ``--yes`` call, a job cancel or add (the
    claim release is a write of ticket-queue and is counted by ``released``)."""
    return [
        c
        for c in env.fakes.calls()
        if "--yes" in c.argv or c.tool == "jobsctl" and c.command in (("cancel",), ("add",))
    ]


def argv_value(argv: Sequence[str], flag: str) -> str | None:
    """The value after ``flag`` (``--flag value``), or of ``--flag=value``."""
    for index, token in enumerate(argv):
        if token == flag and index + 1 < len(argv):
            return argv[index + 1]
        if token.startswith(f"{flag}="):
            return token.partition("=")[2]
    return None


@dataclass
class Direct:
    result: RestoreResult
    store: Store


def restore_direct(
    env: StartEnv,
    *,
    cause: str = "repair",
    release: ReleaseMode = ReleaseMode.PLAIN,
    error: dict[str, Any] | None = None,
    actor: str = "auto:sync",
    decision_ids: tuple[str, ...] = (),
    own_job_id: str | None = None,
    hold_lease: bool = True,
    env_config: str | None = None,
) -> RestoreResult:
    """Call the restorer the way the Repair step does: a fresh process view (own store handle),
    the ticket lease taken, the request carrying it."""
    config = load_config(env_config or env.cfg)
    gateway = Gateway.from_config(config.data)
    store = Store.open("t")
    try:
        claims = Claims.from_config(config, gateway, env.state_dir, store.holder, actor=actor)
        restorer = StoreRestorer(
            config=config,
            gateway=gateway,
            store=store,
            claims=claims,
            state_dir=env.state_dir,
            own_job_id=own_job_id,
        )
        lease = Leases(store).acquire("ticket", WORK_ID, timeout=2) if hold_lease else None
        try:
            return restorer.restore(
                RestoreRequest(
                    work_id=WORK_ID,
                    cause=cause,
                    error=error or {},
                    release=release,
                    actor=actor,
                    decision_ids=decision_ids,
                    lease=lease,
                )
            )
        finally:
            if lease is not None:
                lease.release()
    finally:
        store.close()


__all__ = [
    "FIELDS",
    "OTHER",
    "REPO",
    "SHA_A",
    "SHA_P",
    "SHA_R",
    "SHA_S",
    "SHA_T",
    "live",
    "argv_value",
    "assign_plan",
    "no_job",
    "restore_direct",
    "revert_plans",
    "seed_item",
    "sprint",
    "tool_calls",
    "write_calls",
    "writes",
]
