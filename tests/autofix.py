"""Fixtures of the ``start --auto`` scan-loop tests: numbered ``next`` answers, tickets that the
reporter rule refuses, and the calls a run left behind."""

from __future__ import annotations

from typing import Any

import pytest

from tests.claimfix import next_answer
from tests.startfix import StartEnv, ticket_doc

STRANGER = {"account_id": "acct-evil", "display_name": "M"}
ASK = "{to: In Progress, from: [To Do], assign: me}"


def capacity(free: int | None) -> dict[str, Any]:
    queue = {
        "queue": "tickets",
        "known": True,
        "cap": None if free is None else 2,
        "running": 0,
        "queued": 0,
        "free": free,
        "effective_free": free,
    }
    return {"queues": [queue], "global": {"cap": None, "running": 0, "queued": 0, "free": None}}


def claims(env: StartEnv, *keys: str, then_empty: bool = False) -> None:
    """``next --claim`` hands out ``keys`` in order (then the empty answer)."""
    # ``nth`` counts over the whole call log, so a second arming in one test continues the count
    done = len(env.calls("ticket-queue", "next"))
    for index, key in enumerate(keys, done + 1):
        env.fakes.respond(
            "ticket-queue",
            "next",
            payload=next_answer(key, holder=env.holder),
            nth=index,
        )
    if then_empty:
        env.fakes.respond(
            "ticket-queue", "next", sample="next/claim-empty", code=22, nth=done + len(keys) + 1
        )


def stranger(env: StartEnv, key: str) -> None:
    """The ticket ``key`` was reported by someone untrusted: refused as ``untrusted_reporter``.
    Set before ``env.prime`` (the first matching rule answers)."""
    env.fakes.respond(
        "ticketctl", "get", payload=ticket_doc(key, reporter=STRANGER), argv_has=(key,)
    )


def run_auto(
    env: StartEnv, capsys: pytest.CaptureFixture[str], *args: str, actor: str = "auto:cron"
) -> tuple[int, dict[str, Any]]:
    env.fakes.respond("jobsctl", "capacity", payload=capacity(None))
    return env.start(capsys, "--auto", *args, actor=actor)


def released(env: StartEnv) -> list[tuple[str, ...]]:
    return [c.argv for c in env.calls("ticket-queue", "release")]


def queries(env: StartEnv) -> list[str | None]:
    out: list[str | None] = []
    for call in env.calls("ticket-queue", "next"):
        argv = call.argv
        out.append(argv[argv.index("--query") + 1] if "--query" in argv else None)
    return out
