"""Fixtures for the hook tests: one work reference and one payload per hook."""

from __future__ import annotations

import shlex
import sys
from typing import Any

from ticket_work.hook_payloads import WorkRef, build_payload

REF = WorkRef(
    work_id="main:PROJ-12",
    repo="github.com/example/widgets",
    board="main",
    site="main",
    key="PROJ-12",
    phase="working",
    actor="human:alex",
    decision_ids=("gate-1",),
)
PLAN = {
    "action": "transition",
    "steps": ["transition", "sprint_add"],
    "current_status": "To Do",
    "target_status": "In Progress",
    "plan_sha256": "a" * 64,
    "changes": [{"ticket text": "never goes to a hook"}],
}

# Extra fields of each hook (the common fields come from ``REF``).
FIELDS: dict[str, dict[str, Any]] = {
    "pre-enqueue": {},
    "pre-transition": {"event": "started", "rule": "started", "plan": PLAN},
    "pre-launch": {
        "mode": "interactive",
        "skill": "ticket-work:implement-ticket",
        "branch": "feat/proj-12",
        "base": "main",
    },
    "post-link": {"change": "link", "pr_ids": ["github.com/example/widgets#7"]},
    "post-status": {
        "event": "pr_merged_partial",
        "rule": None,
        "outcome": "applied",
        "reason": None,
        "pending_id": None,
        "pr_ids": ["github.com/example/widgets#7"],
    },
    "post-start-failed": {
        "reason": "no_such_transition",
        "restore_state": "done",
        "dedupe_key": "main:PROJ-12:start_failed:3",
    },
    "post-pending": {
        "pending_id": "pd-abcdefgh",
        "action": "start",
        "event": "started",
        "summary": "Start PROJ-12 needs a confirmation.",
        "reads_third_party": False,
        "tainted": False,
        "expires": "2026-12-08T10:30:15Z",
        "dedupe_key": "pd-abcdefgh",
    },
    "post-attention": {"reason": "pr_idle", "dedupe_key": "main:PROJ-12:pr_idle"},
}


def payload(hook: str, **override: Any) -> dict[str, Any]:
    """The payload of ``hook`` (no ``event_id``: the outbox adds it)."""
    return build_payload(hook, REF, **{**FIELDS[hook], **override})


def sh(code: str) -> str:
    """A hook command that runs Python ``code`` (the hook gets the test's own interpreter)."""
    return f"exec {shlex.quote(sys.executable)} -c {shlex.quote(code)}"
