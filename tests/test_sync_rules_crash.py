"""Crash windows of the sync Rules step, as process tests: a child ``ticket-work sync`` is killed
(SIGKILL) just before or after one call to a sibling; a later run converges without repeating a
ticket write that landed, and a run over the converged store changes nothing (docs/interface.md:
Sync order, Events, Apply outcomes)."""

from __future__ import annotations

import signal
from pathlib import Path

import pytest

from tests.claimfix import entry, listing
from tests.fakes import FakeTools
from tests.rulesfix import (
    MERGED,
    PR,
    events,
    item,
    quiet,
    rules_env,
    seed,
    sync_child,
    table,
    writes,
)
from tests.startfix import KEY, SHA_T, StartEnv, plan_doc

WRITE = ("--yes",)
# (name, when, tool, command, argv_has, the ticket status after the crash)
WINDOWS = [
    ("before-live-read", "before", "ticketctl", "get", (), "In Review"),
    ("after-live-read", "after", "ticketctl", "get", (), "In Review"),
    ("before-plan", "before", "ticketctl", "transition", ("--dry-run",), "In Review"),
    ("after-plan", "after", "ticketctl", "transition", ("--dry-run",), "In Review"),
    ("before-write", "before", "ticketctl", "transition", WRITE, "In Review"),
    ("after-write", "after", "ticketctl", "transition", WRITE, "Done"),
    ("after-agent-show", "after", "agent-spawn", "show", (), "In Review"),
    ("after-discovery", "after", "forgectl", "prs", (), "In Review"),
]


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    made = rules_env(monkeypatch, fakes, tmp_path, MERGED)
    seed(made, [PR(1, state="merged")], live="In Review")
    return made


def landed(env: StartEnv) -> int:
    return len([c for c in writes(env) if c.exit is not None])


def converge(env: StartEnv, status: str) -> None:
    """The answers of a run after the crash: the ticket is where the crash left it, and a ticket
    that already is at the target gives an empty plan."""
    env.fakes.reset_rules()
    env.fakes.respond("ticket-queue", "claims", payload=listing(entry(KEY, holder=env.holder)))
    quiet(env, live=status)
    if status == "Done":
        env.fakes.respond(
            "ticketctl",
            "transition",
            payload=plan_doc("transition", [], SHA_T),
            argv_has=("--dry-run",),
            first=True,
        )


@pytest.mark.parametrize(
    ("when", "tool", "command", "has", "after"),
    [w[1:] for w in WINDOWS],
    ids=[w[0] for w in WINDOWS],
)
def test_a_later_sync_finishes_a_sync_killed_anywhere_without_repeating_a_write(
    env: StartEnv, when: str, tool: str, command: str, has: tuple[str, ...], after: str
) -> None:
    env.fakes.crash(when, tool, command, argv_has=has, first=True)
    proc = sync_child(env)
    assert proc.returncode == -signal.SIGKILL, (proc.returncode, proc.stderr[-400:])
    done = landed(env)
    converge(env, after)
    proc = sync_child(env)
    assert proc.returncode == 0, (proc.stdout[-600:], proc.stderr[-600:])
    assert landed(env) - done <= 1 and landed(env) <= 1  # a write that landed is not repeated
    assert [k for k in events(env) if k[0] == "pr_merged"]
    assert next(v for k, v in events(env).items() if k[0] == "pr_merged") == ("applied", None)
    assert item(env)["phase"] == "merged"
    settled = (table(env, "events"), table(env, "work_items"), len(writes(env)))
    proc = sync_child(env)
    assert proc.returncode == 0, proc.stderr[-400:]
    assert (table(env, "events"), table(env, "work_items"), len(writes(env))) == settled
    assert table(env, "outbox") == []  # every post hook was delivered


def test_a_recorded_event_whose_phase_was_not_stored_is_finished_by_the_next_sync(
    env: StartEnv,
) -> None:
    """The event row and its hook landed (the writer's own transaction) and the run died before
    the phase moved: the next run derives the same events, finds nothing due and still sets the
    phase and ``merge_wait``."""
    from ticket_work.events import pr_set_key

    env.store.conn.execute(
        "INSERT INTO events(work_id, event, event_key, outcome, reason, rule, ts) "
        "VALUES ('main:DEMO-2', 'pr_merged', ?, 'applied', NULL, 'pr_merged', "
        "'2026-12-07T11:59:00Z')",
        (pr_set_key(["PR_1"]),),
    )
    env.store.conn.commit()
    converge(env, "Done")
    proc = sync_child(env)
    assert proc.returncode == 0, proc.stderr[-400:]
    assert item(env)["phase"] == "merged" and writes(env) == []


def test_a_crash_between_the_read_and_the_event_step_loses_no_event(
    env: StartEnv,
) -> None:
    """Events come from the facts the Read step stored and the events recorded, never from the
    facts before the read: a run killed right after the read (here, after the claim listing of the
    step before it) leaves the facts in the store, and the next run records the event."""
    env.fakes.crash("after", "forgectl", "prs", first=True)
    proc = sync_child(env)
    assert proc.returncode == -signal.SIGKILL
    assert events(env) == {} and writes(env) == []
    converge(env, "In Review")
    proc = sync_child(env)
    assert proc.returncode == 0
    assert "pr_merged" in {k[0] for k in events(env)}
