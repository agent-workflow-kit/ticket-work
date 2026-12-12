"""The status map: rule loading and event evaluation.

docs/interface.md (Status map, Rule fields, Apply outcomes) is normative. This module is pure: no
I/O, no subprocess, no clock. ticket-work ships no status names; every name comes from the
user's config. Rule loading is a second, defensive check after the JSON Schema and raises
``ConfigError`` naming the offending key. Live ticket data and events are untrusted.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from .config import ConfigError, started_confirm_problem
from .events import EVENT_NAMES, PR_EVENT_ORDER, Event

CONFIRM_VALUES: Final = ("ask", "auto", "never")
MAX_STATUS_NAME = 64
MAX_FROM = 32
MAX_RESOLUTION = 128
_RULE_FIELDS = frozenset({"to", "from", "resolution", "confirm", "comment", "assign"})
_STARTED_FIELDS = _RULE_FIELDS | {"sprint"}

# Outcome classes (Events): final outcomes never run again, retry-on-change ones run again when
# the rule text or the seen ticket status changed, an open pending record is final while open.
FINAL_SKIP_REASONS: Final = frozenset({"no_rule", "never", "caught_up", "item_diverged"})
RETRY_SKIP_REASONS: Final = frozenset({"from_mismatch", "vetoed"})


@dataclass(frozen=True)
class Rule:
    """One loaded rule. ``confirm`` is resolved (the rule's own value, else the default)."""

    event: str
    to: str
    from_: tuple[str, ...] | None
    confirm: str
    resolution: str | None = None
    comment: bool = False
    assign: str | None = None
    sprint: str | int | None = None

    def canonical(self) -> dict[str, Any]:
        return {
            "event": self.event,
            "to": self.to,
            "from": sorted(self.from_) if self.from_ is not None else None,  # order is no change
            "confirm": self.confirm,
            "resolution": self.resolution,
            "comment": self.comment,
            "assign": self.assign,
            "sprint": self.sprint,
        }


@dataclass(frozen=True)
class StatusMap:
    """The loaded rules of one board, by event name."""

    rules: Mapping[str, Rule]

    def active(self, event: str) -> Rule | None:
        """The rule of ``event`` unless there is none or it is ``confirm: never``."""
        rule = self.rules.get(event)
        return None if rule is None or rule.confirm == "never" else rule


def rule_hash(rule: Rule) -> str:
    """A stable hash of the rule text (retry-on-change compares it with the stored one)."""
    text = json.dumps(rule.canonical(), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _fail(key: str, message: str) -> ConfigError:
    return ConfigError(
        f"invalid config: {key}: {message}", key=key, errors=[{"key": key, "message": message}]
    )


def _status_name(value: object, key: str) -> str:
    if (
        not isinstance(value, str)
        or not 0 < len(value) <= MAX_STATUS_NAME
        or not value.isprintable()
    ):
        raise _fail(key, f"expected a printable status name of 1 to {MAX_STATUS_NAME} characters")
    return value


def _load_rule(event: str, raw: object, where: str, default_confirm: str) -> Rule:
    if not isinstance(raw, Mapping):
        raise _fail(where, "expected a rule object")
    allowed = _STARTED_FIELDS if event == "started" else _RULE_FIELDS
    for name in sorted(raw, key=str):
        if name not in allowed:
            raise _fail(f"{where}.{name}", "unknown rule field")
    if "to" not in raw:
        raise _fail(f"{where}.to", "is required")
    to = _status_name(raw["to"], f"{where}.to")
    from_: tuple[str, ...] | None = None
    if "from" in raw:
        values = raw["from"]
        if not isinstance(values, list) or not 0 < len(values) <= MAX_FROM:
            raise _fail(f"{where}.from", f"expected a list of 1 to {MAX_FROM} status names")
        from_ = tuple(
            dict.fromkeys(_status_name(v, f"{where}.from[{i}]") for i, v in enumerate(values))
        )
    elif event == "started":
        raise _fail(f"{where}.from", "is required for started")
    resolution = raw.get("resolution")
    if "resolution" in raw and (
        not isinstance(resolution, str)
        or not 0 < len(resolution) <= MAX_RESOLUTION
        or not resolution.isprintable()
    ):
        raise _fail(f"{where}.resolution", f"expected 1 to {MAX_RESOLUTION} printable characters")
    confirm = raw.get("confirm", default_confirm)
    if confirm not in CONFIRM_VALUES or not isinstance(confirm, str):
        raise _fail(f"{where}.confirm", "must be ask, auto or never")
    if event == "started":
        problem = started_confirm_problem(raw, default_confirm)
        if problem is not None:
            raise _fail(f"{where}.confirm", problem)
    comment = raw.get("comment", False)
    if not isinstance(comment, bool):
        raise _fail(f"{where}.comment", "must be true or false")
    assign = raw.get("assign")
    if "assign" in raw and assign != "me":
        raise _fail(f"{where}.assign", "must be me (none and account ids are not allowed)")
    sprint = raw.get("sprint")
    if "sprint" in raw and not (
        sprint in ("open", "next")
        or (isinstance(sprint, int) and not isinstance(sprint, bool) and sprint >= 1)
    ):
        raise _fail(f"{where}.sprint", "must be open, next or a positive sprint id")
    return Rule(
        event=event,
        to=to,
        from_=from_,
        confirm=confirm,
        resolution=resolution,
        comment=comment,
        assign=assign,
        sprint=sprint,
    )


def status_map_from_config(board: str, raw: object, default_confirm: str = "ask") -> StatusMap:
    """Build the map of ``boards.<board>.status_map``. A missing ``started`` rule is not an
    error here (``validate`` reports ``board_started_missing``). Raises ``ConfigError`` naming
    the key of the first offending rule or field."""
    where = f"boards.{board}.status_map"
    if raw is None:
        raw = {}
    if not isinstance(raw, Mapping):
        raise _fail(where, "expected an object keyed by event name")
    if default_confirm not in CONFIRM_VALUES:
        raise _fail("defaults.confirm", "must be ask, auto or never")
    rules: dict[str, Rule] = {}
    for event in sorted(raw, key=str):
        if event not in EVENT_NAMES:
            raise _fail(f"{where}.{event}", "unknown event")
        rules[event] = _load_rule(event, raw[event], f"{where}.{event}", default_confirm)
    return StatusMap(rules)


# ----------------------------------------------------------------------------------------------
# Evaluation


@dataclass(frozen=True)
class Evaluation:
    """The decision for one due event: apply ``rule`` or skip with ``skip_reason``.

    ``already_at_target`` is true when the live status equals the rule's target (a rule whose
    target equals the live status is applied whatever its ``from``; ticketctl answers
    ``unchanged``)."""

    event: Event
    rule: Rule | None
    skip_reason: str | None
    already_at_target: bool = False

    @property
    def apply(self) -> bool:
        return self.skip_reason is None


def effective_from(rule: Rule, caught_up: Sequence[Rule]) -> tuple[str, ...] | None:
    """The statuses the ``from`` guard accepts through the catch-up chain (Events): the rule's
    ``from`` (``None`` when it has none: no guard) widened, walking the caught-up rules latest
    first, by the ``from`` of each one whose ``to`` is already accepted. A caught-up rule without
    ``from`` adds nothing (the narrower reading). The order of the result is stable."""
    if rule.from_ is None:
        return None
    allowed = dict.fromkeys(rule.from_)
    for earlier in reversed(caught_up):
        if earlier.to in allowed and earlier.from_ is not None:
            allowed.update(dict.fromkeys(earlier.from_))
    return tuple(allowed)


def guard_passes(rule: Rule, caught_up: Sequence[Rule], live_status: str | None) -> bool:
    """The ``from`` guard with the catch-up chain (Events). ``caught_up`` lists the rules of the
    caught-up events in event order (earliest first); ``effective_from`` widens the rule's
    ``from`` through it and the guard passes when the live status is in the result. A rule without
    ``from`` has no guard, but it is not applied while the live status is unreadable (not text, or
    empty): the outcome is ``from_mismatch``, which is re-evaluated once a status is seen."""
    if not isinstance(live_status, str) or not live_status:
        return False
    allowed = effective_from(rule, caught_up)
    return allowed is None or live_status in allowed


def evaluate_with_chain(
    rule: Rule | None, event: Event, caught_up: Sequence[Rule], live_status: str | None
) -> Evaluation:
    """One event evaluated alone against ``rule`` with the rules of the events it caught up (the
    chain ``evaluate_due`` builds): what ``rulewrite`` needs to re-judge an event after a stale
    answer or a confirmation without losing the chain. A ``None`` or ``confirm: never`` rule is a
    skip (``no_rule``, ``never``)."""
    smap = StatusMap({event.name: rule} if rule is not None else {})
    return _evaluate(smap, event, caught_up, live_status)


def evaluate_due(
    smap: StatusMap, due: Iterable[Event], live_status: str | None
) -> tuple[Evaluation, ...]:
    """Decide every due event of one evaluation, in canonical event order.

    Pull request events are ordered ``pr_opened``, ``pr_ready``, then ``pr_merged`` or
    ``pr_closed_unmerged`` (events of one name keep the given order, oldest first). The latest one
    that has a rule (not ``confirm: never``) is evaluated; every pull request event before it is
    ``caught_up``, every one after it ``no_rule`` (``never`` when its rule is ``confirm: never``).
    Every other event is evaluated alone. An unknown event name is ``no_rule``.

    The caller must pass every pull request event of the item that is still live, including the
    ones already applied (they are final and only shape the catch-up). A stale retry event
    evaluated alone, after a later pull request event was applied, would apply again.
    The sync Rules step (``rulestep``) builds that set from the live pull request events of the
    item, whatever their stored outcome."""
    events = list(due)
    order = {name: i for i, name in enumerate(EVENT_NAMES)}
    events.sort(key=lambda e: order.get(e.name, len(order)))  # stable
    pr_events = [e for e in events if e.name in PR_EVENT_ORDER]
    latest = max(
        (i for i, e in enumerate(pr_events) if smap.active(e.name) is not None), default=None
    )
    caught: list[Rule] = []
    out: list[Evaluation] = []
    index = -1
    for event in events:
        if event.name not in PR_EVENT_ORDER:
            out.append(_evaluate(smap, event, (), live_status))
            continue
        index += 1
        if latest is None or index > latest:
            out.append(_skip(smap, event))
        elif index < latest:
            out.append(Evaluation(event, smap.active(event.name), "caught_up"))
            rule = smap.active(event.name)
            if rule is not None:
                caught.append(rule)
        else:
            out.append(_evaluate(smap, event, caught, live_status))
    return tuple(out)


def _skip(smap: StatusMap, event: Event) -> Evaluation:
    rule = smap.rules.get(event.name)
    reason = "never" if rule is not None and rule.confirm == "never" else "no_rule"
    return Evaluation(event, rule, reason)


def _evaluate(
    smap: StatusMap, event: Event, caught_up: Sequence[Rule], live_status: str | None
) -> Evaluation:
    rule = smap.active(event.name)
    if rule is None:
        return _skip(smap, event)
    if isinstance(live_status, str) and live_status == rule.to:
        return Evaluation(event, rule, None, already_at_target=True)
    if guard_passes(rule, caught_up, live_status):
        return Evaluation(event, rule, None)
    return Evaluation(event, rule, "from_mismatch")


@dataclass(frozen=True)
class StoredEvent:
    """A recorded event: its outcome, skip reason, rule hash and the status seen then."""

    outcome: str
    reason: str | None = None
    rule_hash: str | None = None
    seen_status: str | None = None


def needs_reevaluation(
    stored: StoredEvent | None, current_rule_hash: str | None, live_status: str | None
) -> bool:
    """Whether a recorded event is evaluated again.

    A new event always is. ``applied``, ``declined``, an open ``pending`` and the skips
    ``no_rule``, ``never``, ``caught_up`` and ``item_diverged`` are final. ``from_mismatch``,
    ``vetoed`` and ``failed`` retry only when the rule text changed or the live status differs
    from the one seen at the last evaluation. An outcome that is not known is final.

    This looks at one stored event. A retry event whose item has since applied a later pull
    request event must be evaluated together with it (see ``evaluate_due``), not alone: the sync
    Rules step passes every live pull request event."""
    if stored is None:
        return True
    retry = stored.outcome == "failed" or (
        stored.outcome == "skipped" and stored.reason in RETRY_SKIP_REASONS
    )
    if not retry:
        return False
    return stored.rule_hash != current_rule_hash or stored.seen_status != live_status
