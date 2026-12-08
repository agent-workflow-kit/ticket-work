"""Pure helpers for the ticketctl side of the start order: the ``get`` document, the plans of
``transition`` and ``sprint add`` and what is derived from them (previous, intent, started
status, display changes).

No I/O. The calls themselves are made by ``start.py`` through the gateway. Everything read here is
untrusted ticket data: values that are echoed are sanitized and capped, and nothing is evaluated.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from .keys import is_key
from .sanitize import sanitize_text

TICKET_FIELDS: Final = (
    "key,status,type,labels,assignee,reporter,estimate,blocked,parent,epic,sprints,title,"
    "description,acceptance_criteria,links"
)
STATUS_LIMIT: Final = 64
MAX_CHANGES: Final = 64
MAX_PLAN_STEPS: Final = 16
# Sprint states whose ids are the ticket's "previous" sprints (Start order step 3).
PREVIOUS_SPRINT_STATES: Final = frozenset({"active", "future"})
STEP_KINDS: Final = frozenset(
    {"assign", "transition", "sprint_add", "sprint_remove", "set_fields", "add_comment"}
)


def first_ticket(data: Any) -> dict[str, Any] | None:
    """The one ticket of a ``get`` document, or ``None``."""
    if not isinstance(data, dict):
        return None
    tickets = data.get("tickets")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    if not isinstance(tickets, list) or len(tickets) != 1:  # pyright: ignore[reportUnknownArgumentType]
        return None
    ticket = tickets[0]  # pyright: ignore[reportUnknownVariableType]
    return ticket if isinstance(ticket, dict) else None  # pyright: ignore[reportUnknownVariableType]


def canonical_key(ticket: Mapping[str, Any]) -> str | None:
    key = ticket.get("key")
    return key if is_key(key) else None


def status_name(ticket: Mapping[str, Any]) -> str | None:
    status = ticket.get("status")
    name = status.get("name") if isinstance(status, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    return name if isinstance(name, str) and name else None


def account_id(person: Any) -> str | None:
    value = person.get("account_id") if isinstance(person, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    return value if isinstance(value, str) and value else None


def epic_key(ticket: Mapping[str, Any]) -> str | None:
    epic = ticket.get("epic")
    key = epic.get("key") if isinstance(epic, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    return key if isinstance(key, str) and key else None


def issue_type(ticket: Mapping[str, Any]) -> str | None:
    kind = ticket.get("type")
    name = kind.get("name") if isinstance(kind, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    return name if isinstance(name, str) else None


def labels_of(ticket: Mapping[str, Any]) -> list[str]:
    raw = ticket.get("labels")
    if not isinstance(raw, list):
        return []
    return [x for x in raw if isinstance(x, str)]  # pyright: ignore[reportUnknownVariableType]


def previous_of(ticket: Mapping[str, Any]) -> dict[str, Any]:
    """``previous``: the live status name and the ids of the active and future sprints."""
    ids: list[int] = []
    sprints = ticket.get("sprints")
    for sprint in sprints if isinstance(sprints, list) else []:  # pyright: ignore[reportUnknownVariableType]
        if not isinstance(sprint, dict) or sprint.get("state") not in PREVIOUS_SPRINT_STATES:  # pyright: ignore[reportUnknownMemberType]
            continue
        raw = sprint.get("id")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
            ids.append(raw)
        elif isinstance(raw, str) and raw.isascii() and raw.isdigit():
            ids.append(int(raw))
    return {"status": status_name(ticket), "sprint_ids": ids}


def prompt_bytes(ticket: Mapping[str, Any]) -> int:
    """The size of the ticket text a prompt carries (comments excluded): title, description,
    acceptance criteria and the titles and keys of the parent, epic and links."""
    parts: list[str] = []
    for name in ("title", "description", "acceptance_criteria"):
        value = ticket.get(name)
        if isinstance(value, str):
            parts.append(value)
    for name in ("parent", "epic"):
        related = ticket.get(name)
        if isinstance(related, dict):
            parts += [v for v in related.values() if isinstance(v, str)]  # pyright: ignore[reportUnknownVariableType, reportUnknownMemberType]
    links = ticket.get("links")
    for link in links if isinstance(links, list) else []:  # pyright: ignore[reportUnknownVariableType]
        if isinstance(link, dict):
            parts += [v for v in link.values() if isinstance(v, str)]  # pyright: ignore[reportUnknownVariableType, reportUnknownMemberType]
    return sum(len(p.encode("utf-8", errors="replace")) for p in parts)


# --- plans --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Plan:
    """One ticketctl dry-run plan, reduced to what ticket-work keeps. ``raw`` is the whole plan
    object (never sent to a hook or stored with a pending record)."""

    action: str
    kinds: tuple[str, ...]
    sha256: str
    current_status: str | None
    target_status: str | None
    changes: tuple[Mapping[str, Any], ...] = field(default=())
    sprint_id: int | None = None
    warnings: tuple[str, ...] = ()

    @property
    def empty(self) -> bool:
        """A plan with no step is the plan of an unchanged run."""
        return not self.kinds

    def summary(self) -> dict[str, Any]:
        """The five fields of a plan as hooks and pending records see them."""
        return {
            "action": self.action,
            "steps": list(self.kinds),
            "current_status": self.current_status,
            "target_status": self.target_status,
            "plan_sha256": self.sha256,
        }

    def full(self) -> dict[str, Any]:
        """``summary`` plus the display changes (the form of the start result's ``plans``)."""
        return {**self.summary(), "changes": [dict(c) for c in self.changes[:MAX_CHANGES]]}


class PlanError(ValueError):
    """A plan document that does not have the expected shape."""


def _name_of(value: Any) -> str | None:
    if isinstance(value, dict):
        name = value.get("name")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        return name if isinstance(name, str) else None
    return value if isinstance(value, str) else None


def parse_plan(data: Any, *, live_status: str | None) -> Plan:
    if not isinstance(data, dict):
        raise PlanError("the plan is not an object")
    raw: dict[str, Any] = data  # pyright: ignore[reportUnknownVariableType]
    action = raw.get("action")
    sha = raw.get("plan_sha256")
    steps = raw.get("steps")
    if (
        not isinstance(action, str)
        or not isinstance(sha, str)
        or len(sha) != 64
        or not isinstance(steps, list)
        or len(steps) > MAX_PLAN_STEPS  # pyright: ignore[reportUnknownArgumentType]
    ):
        raise PlanError("the plan has no action, steps or hash")
    kinds: list[str] = []
    target: str | None = None
    sprint_id: int | None = None
    for step in steps:  # pyright: ignore[reportUnknownVariableType]
        kind = step.get("kind") if isinstance(step, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if kind not in STEP_KINDS:
            raise PlanError("the plan has a step of an unknown kind")
        kinds.append(str(kind))
        if kind == "transition" and isinstance(step.get("to"), str):  # pyright: ignore[reportUnknownMemberType]
            target = step["to"]  # pyright: ignore[reportUnknownVariableType]
        if kind == "sprint_add":
            sprint = step.get("sprint")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            if isinstance(sprint, str) and sprint.isascii() and sprint.isdigit():
                sprint_id = int(sprint)
    changes = raw.get("changes")
    kept: list[Mapping[str, Any]] = []
    for c in changes if isinstance(changes, list) else []:  # pyright: ignore[reportUnknownVariableType]
        if isinstance(c, dict) and len(kept) < MAX_CHANGES:
            kept.append(c)  # pyright: ignore[reportUnknownArgumentType]
    current = live_status if action == "transition" else None
    if target is None and action == "transition":
        for change in kept:
            if change.get("name") == "status":
                target = _name_of(change.get("to"))
    warnings_raw = raw.get("warnings")
    warnings = tuple(
        w
        for w in (warnings_raw if isinstance(warnings_raw, list) else [])
        if isinstance(w, str)  # pyright: ignore[reportUnknownVariableType]
    )
    return Plan(
        action=action,
        kinds=tuple(kinds),
        sha256=sha,
        current_status=current,
        target_status=target if action == "transition" else None,
        changes=tuple(kept),
        sprint_id=sprint_id,
        warnings=warnings,
    )


def display(value: Any, limit: int = STATUS_LIMIT) -> str | int | None:
    """One side of a display change: status names, ``me`` or account ids and sprint ids; host text
    capped at 64 characters and sanitized."""
    if value is None:
        return None
    if isinstance(value, bool):
        return sanitize_text(str(value).lower(), limit=limit)
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        return sanitize_text(value, limit=limit)
    if isinstance(value, dict):
        for name in ("name", "account_id", "display_name"):
            inner = value.get(name)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            if isinstance(inner, str):
                return sanitize_text(inner, limit=limit)
        return None
    if isinstance(value, list):
        return sanitize_text(", ".join(str(display(v, limit)) for v in value), limit=limit)  # pyright: ignore[reportUnknownVariableType]
    return None


def display_changes(plan: Plan) -> list[dict[str, Any]]:
    """``details.changes`` of a pending record: ``{step, field, from, to}`` per change."""
    out: list[dict[str, Any]] = []
    for change in plan.changes[:MAX_CHANGES]:
        name = change.get("name")
        if not isinstance(name, str) or not name:
            continue
        out.append(
            {
                "step": plan.action[:32],
                "field": sanitize_text(name, limit=64),
                "from": display(change.get("from")),
                "to": display(change.get("to")),
            }
        )
    return out


def step_entries(plans: Sequence[Plan]) -> list[dict[str, str]]:
    """The write-ahead step list: one display entry per planned write, each ``planned``. Only the
    kinds the work item schema allows (``transition``, ``assign``, ``sprint_add``) are listed."""
    entries: list[dict[str, str]] = []
    for plan in plans:
        for kind in plan.kinds:
            if kind in ("transition", "assign", "sprint_add"):
                entries.append({"step": kind, "status": "planned"})
    return entries


def launch_hash(
    *,
    repo: str,
    base: str,
    branch: str,
    mode: str,
    sandbox: str,
    setting_sources: Sequence[str],
    skill: str,
    reporter_account_id: str | None,
    unattended: bool,
) -> str:
    """sha256 over the sorted JSON of the launch summary (Objects, Launch summary hash)."""
    summary = {
        "repo": repo,
        "base": base,
        "branch": branch,
        "mode": mode,
        "sandbox": sandbox,
        "setting_sources": list(setting_sources),
        "skill": skill,
        "reporter_account_id": reporter_account_id,
        "unattended": unattended,
    }
    text = json.dumps(summary, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def event_key_of(run_token: str) -> str:
    """The key of the ``started`` event: the first 16 hex of the sha256 of the run token."""
    return hashlib.sha256(run_token.encode("utf-8")).hexdigest()[:16]
