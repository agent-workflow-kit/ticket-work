"""Hook payload construction (docs/interface.md, Hooks; ``schemas/hooks/``).

``build_payload`` assembles the common fields from a ``WorkRef`` and the fields of one hook, and
validates the result against the hook's schema, so a payload that carries anything the schema does
not allow (ticket text, an extra key, a bad id) never leaves this module. ``plan_for_hook`` reduces
a ticketctl plan to the five fields a ``pre-transition`` hook gets. The event id of a post hook is
added by ``outbox.enqueue``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .hooks import HOOK_NAMES, HookError, validate_payload
from .sanitize import sanitize_text

STATUS_NAME_LIMIT = 64
_PLAN_FIELDS = ("action", "steps", "current_status", "target_status", "plan_sha256")


@dataclass(frozen=True)
class WorkRef:
    """What every payload says about the work item. ``phase`` is ``None`` for a ``pre-enqueue``
    hook when no work item exists yet."""

    work_id: str
    repo: str
    board: str
    site: str
    key: str
    phase: str | None
    actor: str
    decision_ids: Sequence[str] = ()

    @property
    def labels(self) -> list[str]:
        return [
            f"ticket={self.key}",
            "owner=ticket-work",
            f"repo={self.repo}",
            f"board={self.board}",
        ]


def _status(value: object) -> object:
    """A host status name: untrusted, so sanitized as a line and cut to 64 characters (the
    sanitizer's own cut, which never leaves part of a marker)."""
    if isinstance(value, str):
        return sanitize_text(value, limit=STATUS_NAME_LIMIT)
    return value


def plan_for_hook(plan: Mapping[str, Any]) -> dict[str, Any]:
    """The plan as a hook sees it: ``action``, ``steps``, ``current_status``, ``target_status`` and
    ``plan_sha256``. ``changes`` (ticketctl's dry-run list, which can hold ticket text) is
    dropped."""
    reduced = {name: plan[name] for name in _PLAN_FIELDS if name in plan}
    for name in ("current_status", "target_status"):
        if name in reduced:
            reduced[name] = _status(reduced[name])
    return reduced


def build_payload(hook: str, ref: WorkRef, **fields: Any) -> dict[str, Any]:
    """The payload of ``hook``: the common fields, then ``fields`` (the hook's own). A post hook's
    ``event_id`` is not here; ``outbox.enqueue`` adds it and validates again. Raises
    ``HookError`` when the result does not fit ``schemas/hooks/<hook>.json``."""
    if hook not in HOOK_NAMES:
        raise HookError(f"unknown hook {hook!r}")
    payload: dict[str, Any] = {
        "tool": "ticket-work",
        "hook": hook,
        "object_type": "work",
        "object_id": ref.work_id,
        "repo": ref.repo,
        "labels": ref.labels,
        "board": ref.board,
        "site": ref.site,
        "key": ref.key,
        "phase": ref.phase,
        "actor": ref.actor,
        "decision_ids": list(ref.decision_ids),
        **fields,
    }
    if "plan" in payload:
        payload["plan"] = plan_for_hook(payload["plan"])
    # A post hook is validated with a placeholder id; the real one comes with the outbox row.
    checked = {"event_id": "ev-placeholder", **payload} if hook.startswith("post-") else payload
    validate_payload(hook, checked)
    return payload
