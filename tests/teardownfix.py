"""Fixtures of the teardown tests: a ``merged`` work item whose ``pr_merged`` rule was applied, its
agent torn-down-able (a parked, verified agent), the fakes primed for a clean teardown and the
claim release, and readers of what the run did."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from tests.claimfix import entry, listing
from tests.fakes import Call, FakeTools
from tests.jobfix import AGENT, BRANCH, RECORD
from tests.rulesfix import MERGED, PR, REPO, item, rules_env, seed
from tests.startfix import KEY, WORK_ID, StartEnv, sample
from ticket_work.events import pr_set_key

SHA_MERGED = f"{1:040x}"  # the merged head of PR_1 (``PR.facts``)
SHA_SQUASH = "5" * 40  # a squash commit: never the one teardown gets

DIRTY = {"code": "refused", "reason": "dirty"}


def merged_env(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    *,
    rules: str = MERGED,
    extra: str = "",
    prs: list[PR] | None = None,
    outcome: str | None = "applied",
    reason: str | None = None,
    **columns: Any,
) -> StartEnv:
    """A merged item (teardown ``pending``, claim ``held``) with PR_1 merged from its own branch;
    the ``pr_merged`` event has ``outcome`` (``None``: no row at all, ``"reserved"``: a row with
    no outcome)."""
    env = rules_env(monkeypatch, fakes, tmp_path, rules, extra=extra)
    merged = prs if prs is not None else [PR(1, state="merged", head=BRANCH)]
    seed(
        env,
        merged,
        phase="merged",
        live="Done",
        cleanup_teardown="pending",
        cleanup_claim="held",
        **columns,
    )
    if outcome is not None:
        record_merged(env, None if outcome == "reserved" else outcome, reason)
    prime(env)
    return env


def record_merged(env: StartEnv, outcome: str | None, reason: str | None = None) -> None:
    env.store.conn.execute(
        "INSERT OR REPLACE INTO events(work_id, event, event_key, outcome, reason, ts) "
        "VALUES (?, 'pr_merged', ?, ?, ?, '2026-12-07T11:59:00Z')",
        (WORK_ID, pr_set_key(["PR_1"]), outcome, reason),
    )
    env.store.conn.commit()


def prime(env: StartEnv) -> None:
    """The answers of a clean teardown: the agent is parked and ours, its worktree is on the
    item's branch, the teardown works, the release works and the claim is listed."""
    f = env.fakes
    f.respond("wtctl", "show", payload={**sample("wtctl/show/default"), "branch": BRANCH})
    f.respond("ticket-queue", "claims", payload=listing(entry(KEY, holder=env.holder)))


def parked_agent(**agent: Any) -> dict[str, Any]:
    """``agent-spawn show`` of the stored agent with fields of ``agent`` replaced."""
    from tests.jobfix import show_doc

    doc = show_doc(status="parked", park_reason="done", csession_id="cs-abcdefgh", attention=None)
    doc["agent"].update({"last_outcome": "done", "needs_attention": None, "run": 1})
    doc["agent"]["worktree"] = {"record_id": RECORD, "path": "/work/wt", "owned": True}
    doc["agent"].update(agent)
    return copy.deepcopy(doc)


def show_agent(env: StartEnv, **agent: Any) -> None:
    env.fakes.respond("agent-spawn", "show", payload=parked_agent(**agent), first=True)


def tombstone(env: StartEnv) -> None:
    """``agent-spawn show`` and ``teardown`` of a torn-down agent: the tombstone."""
    doc = parked_agent(status="torn_down", torn_down_at="2026-12-07T11:30:00Z")
    doc.update({"session": None, "supervisor": None, "repo_config_changed": None})
    env.fakes.respond("agent-spawn", "show", payload=doc, first=True)


def torn_down_error(env: StartEnv, command: str) -> None:
    env.fakes.fail_error(
        "agent-spawn",
        10,
        "not_found",
        command=command,
        details={"status": "torn_down", "cause": None, "retryable": False, "hint": "gone"},
        first=True,
    )


def refuse(env: StartEnv, reason: str, **fields: Any) -> None:
    env.fakes.fail_error(
        "agent-spawn", 20, "refused", command="teardown", reason=reason, first=True, **fields
    )


def hooks_of(posts: list[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
    """The ``post-attention`` payloads enqueued so far."""
    return [p for h, p in posts if h == "post-attention"]


def teardowns(env: StartEnv) -> list[Call]:
    return env.calls("agent-spawn", "teardown")


def releases(env: StartEnv) -> list[Call]:
    return env.calls("ticket-queue", "release")


def attention_of(env: StartEnv) -> dict[str, Any]:
    return {e["reason"]: e["detail"] for e in json.loads(item(env)["attention"])}


def state_of(env: StartEnv) -> tuple[str, str]:
    row = item(env)
    return row["cleanup_teardown"], row["cleanup_claim"]


__all__ = [
    "AGENT",
    "BRANCH",
    "KEY",
    "REPO",
    "SHA_MERGED",
    "SHA_SQUASH",
    "attention_of",
    "hooks_of",
    "merged_env",
    "parked_agent",
    "prime",
    "record_merged",
    "refuse",
    "releases",
    "show_agent",
    "state_of",
    "teardowns",
    "tombstone",
    "torn_down_error",
]
