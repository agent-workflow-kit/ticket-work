"""Event derivation from the stored per-pull-request facts (the facts the Read step stored).

docs/interface.md (Status map, Events) is normative. This module is pure: no I/O, no subprocess,
no clock. Every fact is untrusted text read from another tool, so a malformed fact is ignored
rather than guessed at (the narrower reading: a pull request that cannot be read drives nothing).

An event is identified by ``(name, key)`` inside one work item. ``pr_events`` says which pull
request events hold *now*; ``due_events`` removes those already recorded, so an event never fires
twice (a second linked pull request does not re-fire ``pr_opened``). Whether a pull request
counts and whether a merged one landed (PR linking) are decided by the linking code; they arrive
here as the booleans ``PrFact.counts`` and ``PrFact.landed``.
"""

from __future__ import annotations

import hashlib
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from typing import Final

ONCE: Final = "once"

# The closed event list, in the canonical order used to evaluate events that are due together.
EVENT_NAMES: Final = (
    "started",
    "pr_opened",
    "pr_ready",
    "pr_merged",
    "pr_closed_unmerged",
    "agent_blocked",
    "agent_failed",
    "stopped",
)
# The pull request events. They are caught up in the order they have in ``EVENT_NAMES`` (this
# tuple is only used to tell them from the other events): the latest one with a rule is applied.
PR_EVENT_ORDER: Final = ("pr_opened", "pr_ready", "pr_merged", "pr_closed_unmerged")

BLOCKED_ATTENTION: Final = frozenset({"blocked", "escalated"})
FAILED_ATTENTION: Final = frozenset({"failed", "timeout", "lost", "unreported"})
PR_STATES: Final = frozenset({"open", "closed", "merged"})
MERGE_WAIT_REASONS: Final = ("not_landed", "others_open", "agent_unfinished")


@dataclass(frozen=True)
class Event:
    """One event of a work item: its name and its event key."""

    name: str
    key: str

    @property
    def ident(self) -> tuple[str, str]:
        return (self.name, self.key)


@dataclass(frozen=True)
class PrFact:
    """The facts of one linked pull request that drive events.

    ``state`` is ``open``, ``closed`` or ``merged``; ``counts`` and ``landed`` come from the
    linking rules (a non-counting pull request drives no event; ``landed`` is only read for a
    merged one).
    """

    pr_id: str
    state: str
    draft: bool
    counts: bool = True
    landed: bool = False


@dataclass(frozen=True)
class ArtifactPr:
    """One entry of ``last_artifact.prs`` joined with the link it names, when there is one.

    ``link_state`` is the linked pull request's state (``None`` when no link exists)."""

    verdict: str
    link_state: str | None = None
    link_ignored: bool = False


@dataclass(frozen=True)
class AgentFacts:
    """What the ``pr_merged`` agent condition and the agent events read.

    ``adoption`` is the Agent adoption result (``adopted``, ``none`` or ``unknown``). ``unknown``
    fails the condition even when an agent id is stored; ``none`` counts only when no agent id
    is stored. ``attention`` is the agent attention value (or ``None``).
    ``artifact_problem`` is true when the stored artifact is invalid or missing.
    """

    agent_id: str | None = None
    run: str | None = None
    torn_down: bool = False
    live: bool = False
    last_outcome: str | None = None
    attention: str | None = None
    artifact_problem: bool = False
    artifact_valid: bool = False
    artifact_prs: Sequence[ArtifactPr] = ()
    adoption: str | None = None
    job_active: bool = False
    agent_missing: bool = False


def _digest16(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def started_event(run_token: str) -> Event:
    """``started``: once per start attempt, keyed by the first 16 hex of sha256 of the run token."""
    return Event("started", _digest16(run_token))


def stopped_event() -> Event:
    return Event("stopped", ONCE)


def pr_set_key(pr_ids: Iterable[str]) -> str:
    """The key of ``pr_merged`` and ``pr_closed_unmerged``: the first 16 hex of sha256 of the
    sorted ``pr_id`` values joined by ``,``."""
    return _digest16(",".join(sorted(pr_ids)))


def _classify(facts: Iterable[PrFact]) -> tuple[list[PrFact], bool]:
    """Split the facts into the readable counting pull requests and a flag ``unsure``.

    ``unsure`` is true when some fact that could count cannot be read: not a ``PrFact``, an empty
    or non-text ``pr_id``, an unknown state, a ``counts`` that is not a bool, or a repeated
    ``pr_id`` whose states conflict. Such a fact might be an open pull request, so the caller
    must not let the readable ones fire terminal events. A fact with ``counts`` exactly false
    is ignored."""
    out: list[PrFact] = []
    states: dict[str, str] = {}
    unsure = False
    for fact in facts:
        if not (
            isinstance(fact, PrFact)
            and isinstance(fact.pr_id, str)
            and fact.pr_id
            and isinstance(fact.counts, bool)
        ):
            unsure = True
            continue
        if fact.counts is False:
            continue  # decided before the state: it cannot block whatever its state says
        if not (isinstance(fact.state, str) and fact.state in PR_STATES):
            unsure = True
            continue
        if fact.pr_id in states:
            unsure = unsure or states[fact.pr_id] != fact.state
            continue
        states[fact.pr_id] = fact.state
        out.append(fact)
    return out, unsure


def agent_condition(agent: AgentFacts) -> bool:
    """The agent condition of ``pr_merged`` (Events).

    A stored job that is not terminal, the attention ``agent_missing`` or an adoption result
    ``unknown`` fail it. Otherwise it holds when the agent is torn down; or no agent is stored
    and adoption returned ``none``; or the agent is not live, its last outcome is ``done`` with a
    valid stored artifact and every artifact pull request is settled (linked and not open,
    rejected, or its link is ignored)."""
    # The spec lists the blockers as making the condition fail, so they beat ``torn_down``. The
    # sync Rules step does not pass the ``agent_missing`` that a torn-down agent itself caused
    # (docs/interface.md: Rules, as implemented (2)).
    if agent.job_active or agent.agent_missing or agent.adoption == "unknown":
        return False
    if agent.torn_down:
        return True
    if agent.agent_id is None:
        return agent.adoption == "none"
    if agent.live or agent.last_outcome != "done" or agent.artifact_valid is not True:
        return False
    if not isinstance(agent.artifact_prs, (tuple, list)):
        return False  # a container that cannot be read is not settled
    return all(_settled(entry) for entry in agent.artifact_prs)


def _settled(entry: ArtifactPr) -> bool:
    if not isinstance(entry, ArtifactPr):
        return False  # an entry that cannot be read is not settled
    if entry.link_ignored is True or entry.verdict == "rejected":
        return True
    return entry.verdict == "linked" and entry.link_state in ("closed", "merged")


def merge_wait(facts: Iterable[PrFact], agent_ok: bool) -> str | None:
    """Why a merge does not yet fire ``pr_merged`` (``post-status`` ``pr_merged_partial``), or
    ``None`` when no counting pull request merged or the condition holds. When several reasons
    hold, the first of ``not_landed``, ``others_open``, ``agent_unfinished`` is reported."""
    readable, unsure = _classify(facts)
    merged = [f for f in readable if f.state == "merged"]
    if not merged:
        return None
    if not any(f.landed is True for f in merged):
        return "not_landed"
    if unsure or any(f.state == "open" for f in readable):
        return "others_open"  # an unreadable pull request may be open
    if agent_ok is not True:
        return "agent_unfinished"
    return None


def pr_events(facts: Iterable[PrFact], agent_ok: bool) -> tuple[Event, ...]:
    """Every pull request event that holds now, in ``PR_EVENT_ORDER``.

    ``pr_opened``: a counting pull request exists in any state. ``pr_ready``: one is not a draft
    and is open or merged. ``pr_merged``: one merged and landed, none is open and the agent
    condition (``agent_ok``) holds; the key is the merged set. ``pr_closed_unmerged``: every
    counting pull request is closed (so none merged); the key is the whole set."""
    readable, unsure = _classify(facts)
    if unsure or not readable:
        return ()  # an unreadable pull request might change every event: drive nothing
    events = [Event("pr_opened", ONCE)]
    if any(f.draft is False and f.state in ("open", "merged") for f in readable):
        events.append(Event("pr_ready", ONCE))
    merged = [f for f in readable if f.state == "merged"]
    if merge_wait(readable, agent_ok) is None and merged:
        events.append(Event("pr_merged", pr_set_key(f.pr_id for f in merged)))
    if all(f.state == "closed" for f in readable):
        events.append(Event("pr_closed_unmerged", pr_set_key(f.pr_id for f in readable)))
    return tuple(events)


def due_events(
    current: Iterable[Event], recorded: Collection[tuple[str, str]]
) -> tuple[Event, ...]:
    """The events of ``current`` whose ``(name, key)`` is not recorded yet (once per item)."""
    seen = frozenset(recorded)  # one pass, however ``recorded`` is stored
    return tuple(e for e in current if e.ident not in seen)


def agent_events(agent: AgentFacts, phase: str | None = None) -> tuple[Event, ...]:
    """``agent_blocked`` and ``agent_failed`` of the agent's attention and artifact, keyed
    ``<agent id>:<run>``. ``launch_failed`` counts as ``agent_failed`` only while the item is
    ``working`` or ``in_review``; with no agent id or run there is no key and no event."""
    if not (isinstance(agent.agent_id, str) and agent.agent_id and isinstance(agent.run, str)):
        return ()
    if not agent.run:
        return ()
    key = f"{agent.agent_id}:{agent.run}"
    out: list[Event] = []
    attention = agent.attention if isinstance(agent.attention, str) else None
    if attention in BLOCKED_ATTENTION:
        out.append(Event("agent_blocked", key))
    if (
        attention in FAILED_ATTENTION
        or agent.artifact_problem is True
        or (attention == "launch_failed" and phase in ("working", "in_review"))
    ):
        out.append(Event("agent_failed", key))
    return tuple(out)
