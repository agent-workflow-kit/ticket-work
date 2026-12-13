"""The attention set: reasons, details, and the pure set and clear rules.

docs/interface.md, "Attention reasons" is normative. This module is pure: no I/O, no clock, no
store. The store writers (one transaction under the caller's lease) are in ``attention_store``.

* ``REASONS`` is the closed set (it equals ``schemas/defs.json#/$defs/attention_reason``); an
  unknown reason is refused, never stored.
* ``clean_detail`` turns a detail into its stored form: ``None`` or a small closed object per
  reason. Every text value is sanitized as one line and cut to ``TEXT_LIMIT``, so lower text never
  reaches the store raw. Unknown keys and values of the wrong type are refused.
* The ``Hold`` rules say whether a reason holds *now* from the facts of the item (the reasons that
  the interface derives from facts: pull request, agent, job, status-map state). The reasons set
  at one moment and cleared at another (restore failed, claim lost, ...) clear on a ``Trigger``
  (``CLEARS_ON``). ``reconcile`` in ``attention_store`` applies a set of ``Hold`` results.

Detail shapes (the schemas leave the object open; these are ticket-work's choice):

* ``rule_failed``: ``{event, reason}`` (the shape the interface names).
* ``candidate_link`` and ``superseded``: ``{pr_ids}`` (sorted, unique; a longer list is cut to
  its first ``MAX_IDS``, never refused).
* ``teardown_refused``: ``{code, holders}``, either optional; ``holders`` is an id list as above.
* ``restore_failed``: ``{code}`` from the closed list ``RESTORE_FAILED_CODES``.
* ``sync_failed``: ``{step, code}``, either key optional (``{code: lease_held_long}`` alone).
* every other reason: ``None`` or ``{code}`` (a short token such as ``artifact_invalid``).
"""

from __future__ import annotations

import enum
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final

from .events import BLOCKED_ATTENTION, EVENT_NAMES, FAILED_ATTENTION, AgentFacts
from .exits import Attention
from .sanitize import sanitize_text
from .scope import ACTIVE
from .statusmap import RETRY_SKIP_REASONS, Evaluation, StoredEvent

# Closed set, in the order of the interface table (also the tie-break of every ordering).
REASONS: Final = (
    "restore_failed",
    "pr_idle",
    "pr_closed_unmerged",
    "superseded",
    "ticket_diverged",
    "candidate_link",
    "teardown_refused",
    "agent_blocked",
    "agent_failed",
    "job_held",
    "job_failed",
    "pending_expired",
    "sync_failed",
    "sprint_failed",
    "claim_lost",
    "agent_missing",
    "rule_failed",
)
# Reasons that exist only while the item is in an Active phase (the interface: "never set for
# them"): a set outside ``scope.ACTIVE`` is a no-op.
ACTIVE_ONLY: Final = frozenset({"ticket_diverged", "claim_lost"})
RESTORE_FAILED_CODES: Final = (
    "status_moved",
    "assignee_changed",
    "sprints_changed",
    "sprints_unrestorable",
    "no_such_transition",
    "sprint_closed",
    "step_failed",
)
# The closed ``step`` of a restore failure (where the flow stopped) and the pattern of the lower
# code and reason that may accompany it (the pattern of an error code and reason in defs.json).
RESTORE_FAILED_STEPS: Final = ("job", "read", "config", "status", "assign", "sprint")
LOWER_NAME_RE: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")
TEXT_LIMIT: Final = 128
MAX_IDS: Final = 64


class AttentionError(ValueError):
    """A reason or detail that the closed rules refuse. The message never carries the value."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def check_reason(reason: object) -> str:
    if not isinstance(reason, str) or reason not in REASONS:
        raise AttentionError("unknown_reason", "not an attention reason")
    return reason


# --- details ------------------------------------------------------------------------------------

# reason -> {key: (kind, required)}; kind is ``text``, ``reason``, ``event``, ``restore``,
# ``restore_step``, ``lower_name`` or ``ids``.
_SHAPES: Final[dict[str, dict[str, tuple[str, bool]]]] = {
    "rule_failed": {"event": ("event", True), "reason": ("reason", True)},
    "candidate_link": {"pr_ids": ("ids", True)},
    "superseded": {"pr_ids": ("ids", False)},
    "restore_failed": {
        "code": ("restore", True),
        "step": ("restore_step", False),
        "lower_code": ("lower_name", False),
        "reason": ("lower_name", False),
    },
    "teardown_refused": {"code": ("text", False), "holders": ("ids", False)},
    "sync_failed": {"step": ("text", False), "code": ("text", False)},
}
_DEFAULT_SHAPE: Final = {"code": ("text", False)}


def _text(value: object) -> str:
    if not isinstance(value, str):
        raise AttentionError("invalid_detail", "a detail text is not a string")
    clean = sanitize_text(value, limit=TEXT_LIMIT)
    if not clean:
        raise AttentionError("invalid_detail", "a detail text is empty")
    return clean


def _value(kind: str, value: object) -> object:
    if kind == "text":
        return _text(value)
    if kind == "reason":
        if not isinstance(value, str):
            raise AttentionError("invalid_detail", "a detail text is not a string")
        return sanitize_text(value, limit=TEXT_LIMIT).strip() or "failed"
    if kind == "event":
        if not isinstance(value, str) or value not in EVENT_NAMES:
            raise AttentionError("invalid_detail", "not a status-map event")
        return value
    if kind == "restore":
        if not isinstance(value, str) or value not in RESTORE_FAILED_CODES:
            raise AttentionError("invalid_detail", "not a restore failure code")
        return value
    if kind == "restore_step":
        if not isinstance(value, str) or value not in RESTORE_FAILED_STEPS:
            raise AttentionError("invalid_detail", "not a restore step")
        return value
    if kind == "lower_name":
        if not isinstance(value, str) or LOWER_NAME_RE.fullmatch(value) is None:
            raise AttentionError("invalid_detail", "not a lower code or reason")
        return value
    if not isinstance(value, (list, tuple, set, frozenset)):
        raise AttentionError("invalid_detail", "a detail id list is not a list")
    ids = sorted({_text(item) for item in value})
    if not ids:
        raise AttentionError("invalid_detail", "a detail id list is empty")
    return ids[:MAX_IDS]


def clean_detail(reason: str, detail: object) -> dict[str, Any] | None:
    """The stored form of ``detail`` for ``reason``: ``None`` or a closed, sanitized object.

    A plain string (what ``exits.Attention`` carries) is the ``code`` of a reason whose shape has
    one; any other reason refuses it. Keys are stored sorted."""
    check_reason(reason)
    shape = _SHAPES.get(reason, _DEFAULT_SHAPE)
    if detail is None:
        if any(required for _, required in shape.values()):
            raise AttentionError("invalid_detail", "this reason needs a detail")
        return None
    if isinstance(detail, str):
        if "code" not in shape:
            raise AttentionError("invalid_detail", "this reason takes an object detail")
        detail = {"code": detail}
    if not isinstance(detail, Mapping):
        raise AttentionError("invalid_detail", "a detail is not an object")
    if any(not isinstance(key, str) or key not in shape for key in detail):
        raise AttentionError("invalid_detail", "a detail has a key this reason does not allow")
    out: dict[str, Any] = {}
    for key in sorted(detail):
        out[key] = _value(shape[key][0], detail[key])
    for key, (_, required) in shape.items():
        if required and key not in out:
            raise AttentionError("invalid_detail", "a detail lacks a required key")
    return out or None


def from_exit_attention(item: Attention) -> tuple[str, dict[str, Any] | None]:
    """A lower-exit ``exits.Attention`` as ``(reason, stored detail)``."""
    return item.reason, clean_detail(item.reason, item.detail)


# --- the set and clear rules, pure --------------------------------------------------------------


@dataclass(frozen=True)
class Hold:
    """A reason that holds now, with its (not yet cleaned) detail."""

    detail: object = None


@dataclass(frozen=True)
class PrView:
    """What the pull request rules read. ``created`` and ``activity_at`` are UTC ``ts`` values
    (``None`` when unknown); ``base_ref`` and ``repo`` name the pair rule of ``superseded``."""

    pr_id: str
    state: str  # open, closed or merged
    counts: bool = True
    repo: str | None = None
    base_ref: str | None = None
    created: str | None = None
    activity_at: datetime | None = None


def _counting(prs: Iterable[PrView]) -> list[PrView]:
    return sorted((p for p in prs if p.counts is True), key=lambda p: p.pr_id)


def pr_idle(prs: Iterable[PrView], now: datetime, idle_after: timedelta) -> Hold | None:
    """No activity on any open counting pull request for ``idle_after``. With no open one, or
    when an open one has no known activity time, it does not hold (the narrower reading)."""
    opened = [p for p in _counting(prs) if p.state == "open"]
    if not opened or any(p.activity_at is None for p in opened):
        return None
    newest = max(p.activity_at for p in opened if p.activity_at is not None)
    return Hold() if now - newest >= idle_after else None


def pr_closed_unmerged(prs: Iterable[PrView]) -> Hold | None:
    """Every counting pull request is closed and none merged."""
    counting = _counting(prs)
    return Hold() if counting and all(p.state == "closed" for p in counting) else None


def superseded(prs: Iterable[PrView]) -> Hold | None:
    """A counting pull request with the same repository and ``base_ref`` as an older counting one
    that is open or closed (older: the smaller ``created``; equal or unknown times never pair).
    Detail: the ids of the superseded (older) pull requests."""
    counting = _counting(prs)
    older: set[str] = set()
    for old in counting:
        if old.state not in ("open", "closed") or old.created is None:
            continue
        if old.repo is None or old.base_ref is None:
            continue
        for new in counting:
            if (
                new.pr_id != old.pr_id
                and new.repo == old.repo
                and new.base_ref == old.base_ref
                and new.created is not None
                and new.created > old.created
            ):
                older.add(old.pr_id)
    return Hold({"pr_ids": sorted(older)}) if older else None


def candidate_link(candidate_pr_ids: Iterable[str]) -> Hold | None:
    """A ``candidate`` link exists (none once each is linked or ignored)."""
    ids = sorted(set(candidate_pr_ids))
    return Hold({"pr_ids": ids}) if ids else None


def agent_blocked(agent: AgentFacts) -> Hold | None:
    """The agent's attention is ``blocked`` or ``escalated``; cleared when it is live again or
    its last outcome is ``done``."""
    if agent.attention not in BLOCKED_ATTENTION:
        return None
    if agent.live is True or agent.last_outcome == "done":
        return None
    return Hold({"code": agent.attention})


def agent_failed(
    agent: AgentFacts,
    phase: str,
    *,
    artifact_code: str = "artifact_invalid",
    no_pr_after_done: bool = False,
) -> Hold | None:
    """The agent failed (attention ``failed``, ``timeout``, ``lost``, ``unreported``), is
    ``launch_failed`` in ``working`` or ``in_review``, its artifact is invalid or missing
    (``artifact_code``: ``artifact_invalid`` or ``artifact_missing``), or no pull request exists
    after ``done`` (``no_pr_after_done``, detail ``no_pr``, also with a valid artifact). A later
    run that is live, or ``done`` with a valid artifact and a pull request, clears it."""
    if agent.live is True:
        return None
    if agent.last_outcome == "done" and agent.artifact_valid is True:
        return Hold({"code": "no_pr"}) if no_pr_after_done else None
    if artifact_code not in ("artifact_invalid", "artifact_missing"):
        raise AttentionError("invalid_detail", "not an artifact problem code")
    code: str | None = None
    if agent.attention in FAILED_ATTENTION and isinstance(agent.attention, str):
        code = agent.attention
    elif agent.attention == "launch_failed" and phase in ("working", "in_review"):
        code = "launch_failed"
    elif agent.artifact_problem is True:
        code = artifact_code
    elif no_pr_after_done:
        code = "no_pr"
    return Hold({"code": code}) if code is not None else None


def job_held(held: bool, agent_reported: bool, code: str | None = None) -> Hold | None:
    """A held job with no agent report (launch escalation, manual hold)."""
    return Hold({"code": code} if code else None) if held and not agent_reported else None


def rule_failed_from_evaluation(evaluation: Evaluation) -> Hold | None:
    """A just-made evaluation that already fails: a ``pr_merged`` event skipped with a retry
    reason (``from_mismatch``). Other skips only fire ``post-status``."""
    if evaluation.event.name == "pr_merged" and evaluation.skip_reason in RETRY_SKIP_REASONS:
        return Hold({"event": "pr_merged", "reason": evaluation.skip_reason})
    return None


def rule_failed(recorded: Mapping[str, StoredEvent]) -> Hold | None:
    """The recorded outcomes of a work item's events (``event name`` to ``StoredEvent``): an event
    that ``failed`` (detail reason: its stored reason, else ``failed``), or a ``pr_merged``
    skipped with a retry reason, holds the reason; the first such event in ``EVENT_NAMES`` order
    names the detail. A recorded outcome that was re-evaluated to ``applied``, ``declined`` or a
    final skip no longer holds, so it clears on the next reconcile."""
    for name in EVENT_NAMES:
        stored = recorded.get(name)
        if stored is None:
            continue
        if stored.outcome == "failed":
            return Hold({"event": name, "reason": stored.reason or "failed"})
        if (
            name == "pr_merged"
            and stored.outcome == "skipped"
            and stored.reason in RETRY_SKIP_REASONS
        ):
            return Hold({"event": name, "reason": stored.reason})
    return None


def allowed_in_phase(reason: str, phase: str) -> bool:
    """Whether ``reason`` may be set for an item in ``phase`` (``ACTIVE_ONLY`` reasons: Active)."""
    return reason not in ACTIVE_ONLY or phase in ACTIVE


# --- clear triggers -----------------------------------------------------------------------------


class Trigger(enum.Enum):
    """A moment at which the interface clears reasons outright."""

    RESTART = "restart"  # start of a stopped or failed item
    STOP_ACTIVE = "stop_active"  # stop of a starting, working or in_review item
    STOP_FAILED = "stop_failed"  # stop of a failed item (the dismissal)
    STOP_MERGED = "stop_merged"  # stop of a merged item with outstanding cleanup
    JOB_ADDED = "job_added"  # resume added a new job
    SYNC_OK = "sync_ok"  # the next sync handled the item without error
    TEARDOWN_DONE = "teardown_done"
    MERGED = "merged"  # the item reached phase merged
    CLAIM_HELD = "claim_held"  # the claim is held again
    AGENT_FOUND = "agent_found"  # an agent was adopted or found
    LEFT_ACTIVE = "left_active"  # the item left the Active phases


CLEARS_ON: Final[dict[Trigger, tuple[str, ...]]] = {
    Trigger.RESTART: ("restore_failed", "pending_expired"),
    Trigger.STOP_ACTIVE: tuple(r for r in REASONS if r != "teardown_refused"),
    Trigger.STOP_FAILED: REASONS,
    Trigger.STOP_MERGED: ("teardown_refused", "rule_failed"),
    Trigger.JOB_ADDED: ("job_failed",),
    Trigger.SYNC_OK: ("sync_failed",),
    Trigger.TEARDOWN_DONE: ("teardown_refused",),
    # the pull request flags describe work in progress: an item that merged has none
    Trigger.MERGED: ("pr_idle", "pr_closed_unmerged", "superseded", "sprint_failed"),
    Trigger.CLAIM_HELD: ("claim_lost",),
    Trigger.AGENT_FOUND: ("agent_missing",),
    Trigger.LEFT_ACTIVE: ("ticket_diverged",),
}


def cleared_by(trigger: Trigger) -> tuple[str, ...]:
    """The reasons ``trigger`` clears, in ``REASONS`` order."""
    return tuple(r for r in REASONS if r in CLEARS_ON[trigger])


def holds_sorted(holds: Mapping[str, Hold | None]) -> Sequence[tuple[str, Hold | None]]:
    """``holds`` in ``REASONS`` order; an unknown reason is refused."""
    for reason in holds:
        check_reason(reason)
    return [(r, holds[r]) for r in REASONS if r in holds]
