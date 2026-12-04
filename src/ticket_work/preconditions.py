"""The closed precondition set and the reporter rule.

docs/interface.md (Preconditions, Unattended runs) is normative. This module is pure: no I/O, no
subprocess, no clock. Ticket fields are untrusted: a field of the wrong type is read as unknown,
never as a pass, and no refusal message ever contains ticket text (the caller reports the live
status in ``details.current_status`` and sanitizes it on output).

A check fails closed: a value that ticketctl reports as unknown (or does not report at all) fails
the check and the refusal says it was unknown.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .config import ConfigError

CHECKS = (
    "has_estimate",
    "status_in",
    "assignee",
    "not_blocked",
    "has_parent",
    "in_sprint",
    "labels_absent",
)
MAX_PRECONDITIONS = 64
MAX_VALUES = 64
WILDCARD = "*"

_NAME_RE = re.compile(r"[A-Za-z0-9._-]{1,128}")
_ASSIGNEE_VALUES = ("me", "none", "any")
_SPRINT_VALUES = ("open", "any")
# check -> (kind of argument, allowed values or the longest string of a ``values`` element)
_LIST_CHECKS = {"status_in": 64, "labels_absent": 256}
_SCALAR_CHECKS = {"assignee": _ASSIGNEE_VALUES, "in_sprint": _SPRINT_VALUES}
_MAX_TRUSTED = 256


@dataclass(frozen=True)
class Precondition:
    """One named check of ``boards.<name>.preconditions``."""

    name: str
    check: str
    values: tuple[str, ...] = ()
    value: str | None = None


@dataclass(frozen=True)
class PreconditionFacts:
    """What the checks read. ``None`` means unknown. ``incomplete`` is ticketctl's list of cut
    off parts (it matters for ``labels`` and ``sprints``, whose lists may be partial).
    ``incomplete_unreadable`` is set when the list itself is malformed: every part is then
    treated as possibly incomplete."""

    status: str | None
    assigned: bool | None
    assignee_id: str | None
    me_id: str | None
    has_estimate: bool | None
    blocked: bool | None
    has_parent: bool | None
    labels: Sequence[str] | None
    sprint_states: Sequence[str] | None
    incomplete: frozenset[str] = frozenset()
    incomplete_unreadable: bool = False


@dataclass(frozen=True)
class Refusal:
    rule: str
    check: str
    unknown: bool
    message: str


@dataclass(frozen=True)
class Verdict:
    refusals: tuple[Refusal, ...]

    @property
    def passed(self) -> bool:
        return not self.refusals

    def details(self, current_status: str | None) -> dict[str, Any]:
        """The ``details`` of exit 20 ``precondition_failed``."""
        return {
            "rules": [r.rule for r in self.refusals],
            "current_status": current_status,
            "unknown": [r.rule for r in self.refusals if r.unknown],
        }


# ----------------------------------------------------------------------------------------------
# Loading


def _fail(key: str, message: str) -> ConfigError:
    return ConfigError(
        f"invalid config: {key}: {message}", key=key, errors=[{"key": key, "message": message}]
    )


def preconditions_from_config(board: str, raw: Any) -> tuple[Precondition, ...]:
    """Build the rules of ``boards.<board>.preconditions`` (already schema-validated; this is a
    second, defensive check). An unknown ``check`` fails, naming the offending key."""
    where = f"boards.{board}.preconditions"
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise _fail(where, "expected a list")
    if len(raw) > MAX_PRECONDITIONS:
        raise _fail(where, f"at most {MAX_PRECONDITIONS} preconditions")
    return tuple(_one(f"{where}[{i}]", entry) for i, entry in enumerate(raw))


def _one(at: str, entry: Any) -> Precondition:
    if not isinstance(entry, Mapping):
        raise _fail(at, "expected an object")
    name = entry.get("name")
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        raise _fail(f"{at}.name", "expected 1 to 128 characters of A-Z a-z 0-9 . _ -")
    check = entry.get("check")
    if not isinstance(check, str) or check not in CHECKS:
        shown = check if isinstance(check, str) and len(check) <= 64 else "<invalid>"
        raise _fail(f"{at}.check", f"unknown check {shown!r}; expected one of {', '.join(CHECKS)}")
    wanted = {"name", "check"}
    if check in _LIST_CHECKS:
        wanted.add("values")
    elif check in _SCALAR_CHECKS:
        wanted.add("value")
    for extra in sorted(str(k) for k in entry if k not in wanted):
        raise _fail(f"{at}.{extra}", f"not allowed for check {check}")
    if check in _LIST_CHECKS:
        return Precondition(name, check, values=_values(f"{at}.values", entry, _LIST_CHECKS[check]))
    if check in _SCALAR_CHECKS:
        value = entry.get("value")
        allowed = _SCALAR_CHECKS[check]
        if not isinstance(value, str) or value not in allowed:
            raise _fail(f"{at}.value", f"expected one of {', '.join(allowed)}")
        return Precondition(name, check, value=value)
    return Precondition(name, check)


def _values(at: str, entry: Mapping[str, Any], longest: int) -> tuple[str, ...]:
    values = entry.get("values")
    if not isinstance(values, list) or not 1 <= len(values) <= MAX_VALUES:
        raise _fail(at, f"expected a list of 1 to {MAX_VALUES} strings")
    for i, item in enumerate(values):
        if not isinstance(item, str) or not 1 <= len(item) <= longest:
            raise _fail(f"{at}[{i}]", f"expected 1 to {longest} characters")
    return tuple(values)


# ----------------------------------------------------------------------------------------------
# Facts from a ticketctl ticket


def _finite_number(value: object) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    return isinstance(value, float) and math.isfinite(value)


def part_incomplete(incomplete: frozenset[str], unreadable: bool, part: str) -> bool:
    """Is ``part`` cut off or unavailable? ticketctl names it ``<part>``, ``fields.<part>`` or
    ``<part>.<detail>`` (``truncated``, ``invalid_id``); a malformed list counts for every part."""
    if unreadable:
        return True
    return any(i == part or i == f"fields.{part}" or i.startswith(f"{part}.") for i in incomplete)


def facts_from_ticket(ticket: Mapping[str, Any], me_id: str | None) -> PreconditionFacts:
    """Normalize a ticketctl ticket object. A missing or malformed field is unknown."""
    raw_incomplete = ticket.get("incomplete")
    unreadable = not isinstance(raw_incomplete, list) or not all(
        isinstance(i, str) for i in raw_incomplete
    )
    incomplete = frozenset(
        i
        for i in (raw_incomplete if isinstance(raw_incomplete, list) else [])
        if isinstance(i, str)
    )

    def cut(part: str) -> bool:
        return part_incomplete(incomplete, unreadable, part)

    status = None
    raw_status = ticket.get("status")
    if isinstance(raw_status, Mapping) and isinstance(raw_status.get("name"), str):
        status = raw_status["name"]

    assigned: bool | None = None
    assignee_id: str | None = None
    if "assignee" in ticket:
        who = ticket["assignee"]
        if isinstance(who, Mapping):
            assigned = True
            account = who.get("account_id")
            assignee_id = account if isinstance(account, str) and account else None
        elif who is None and not cut("assignee"):
            assigned = False

    has_estimate: bool | None = None
    if "estimate" in ticket:
        estimate = ticket["estimate"]
        if _finite_number(estimate):
            has_estimate = True
        elif estimate is None and not cut("estimate"):
            has_estimate = False

    blocked: bool | None = None
    raw_blocked = ticket.get("blocked")
    if isinstance(raw_blocked, Mapping) and isinstance(raw_blocked.get("value"), bool):
        blocked = raw_blocked["value"]
        if blocked is False and cut("blocked"):
            blocked = None

    has_parent: bool | None = None
    if "parent" in ticket:
        parent = ticket["parent"]
        if isinstance(parent, Mapping):
            has_parent = True
        elif parent is None and not cut("parent"):
            has_parent = False

    raw_labels = ticket.get("labels")
    labels = (
        tuple(raw_labels)
        if isinstance(raw_labels, list) and all(isinstance(x, str) for x in raw_labels)
        else None
    )

    raw_sprints = ticket.get("sprints")
    sprint_states: tuple[str, ...] | None = None
    if isinstance(raw_sprints, list) and all(
        isinstance(s, Mapping) and isinstance(s.get("state"), str) for s in raw_sprints
    ):
        sprint_states = tuple(s["state"] for s in raw_sprints)

    return PreconditionFacts(
        status=status,
        assigned=assigned,
        assignee_id=assignee_id,
        me_id=me_id if isinstance(me_id, str) and me_id else None,
        has_estimate=has_estimate,
        blocked=blocked,
        has_parent=has_parent,
        labels=labels,
        sprint_states=sprint_states,
        incomplete=incomplete,
        incomplete_unreadable=unreadable,
    )


# ----------------------------------------------------------------------------------------------
# Evaluation

# A check returns None (pass) or (unknown, reason).
_Result = tuple[bool, str] | None


def _unknown(what: str) -> _Result:
    return True, f"{what} is unknown"


def _cut(f: PreconditionFacts, part: str) -> bool:
    return part_incomplete(f.incomplete, f.incomplete_unreadable, part)


def _check_has_estimate(r: Precondition, f: PreconditionFacts) -> _Result:
    if f.has_estimate is None:
        return _unknown("the estimate")
    return None if f.has_estimate else (False, "the ticket has no estimate")


def _check_not_blocked(r: Precondition, f: PreconditionFacts) -> _Result:
    if f.blocked is None:
        return _unknown("the blocked flag")
    return (False, "the ticket is blocked") if f.blocked else None


def _check_has_parent(r: Precondition, f: PreconditionFacts) -> _Result:
    if f.has_parent is None:
        return _unknown("the parent")
    return None if f.has_parent else (False, "the ticket has no parent")


def _check_status_in(r: Precondition, f: PreconditionFacts) -> _Result:
    if f.status is None:
        return _unknown("the status")
    wanted = {v.casefold() for v in r.values}
    if f.status.casefold() in wanted:
        return None
    if _cut(f, "status"):
        return _unknown("the complete status")
    return False, "the status is not one of the allowed statuses"


def _check_assignee(r: Precondition, f: PreconditionFacts) -> _Result:
    if f.assigned is None:
        return _unknown("the assignee")
    if r.value == "any":
        return None if f.assigned else (False, "the ticket has no assignee")
    if r.value == "none":
        return (False, "the ticket is assigned") if f.assigned else None
    if r.value == "me":
        if not f.assigned:
            return False, "the ticket is not assigned to you"
        if not f.me_id:
            return _unknown("your account id")
        if f.assignee_id and f.assignee_id == f.me_id:
            return None
        return False, "the ticket is not assigned to you"
    return _unknown("the required assignee")


def _check_in_sprint(r: Precondition, f: PreconditionFacts) -> _Result:
    if f.sprint_states is None:
        return _unknown("the sprint list")
    if r.value == "any":
        found = bool(f.sprint_states)
        missing = "the ticket is in no sprint"
    elif r.value == "open":
        found = "active" in f.sprint_states
        missing = "the ticket is in no active sprint"
    else:
        return _unknown("the required sprint kind")
    if found:
        return None
    if _cut(f, "sprints"):
        return _unknown("the complete sprint list")
    return False, missing


def _check_labels_absent(r: Precondition, f: PreconditionFacts) -> _Result:
    if f.labels is None:
        return _unknown("the labels")
    banned = {v.casefold() for v in r.values}
    if any(x.casefold() in banned for x in f.labels):
        return False, "the ticket carries a forbidden label"
    if _cut(f, "labels"):
        return _unknown("the complete label list")
    return None


_CHECK_FUNCS = {
    "has_estimate": _check_has_estimate,
    "not_blocked": _check_not_blocked,
    "has_parent": _check_has_parent,
    "status_in": _check_status_in,
    "assignee": _check_assignee,
    "in_sprint": _check_in_sprint,
    "labels_absent": _check_labels_absent,
}


def evaluate(rules: Iterable[Precondition], facts: PreconditionFacts) -> Verdict:
    """Run every rule (all failures are reported, in rule order). A check name outside the
    closed set fails as unknown."""
    refusals: list[Refusal] = []
    for rule in rules:
        func = _CHECK_FUNCS.get(rule.check)
        result = func(rule, facts) if func else _unknown("the check")
        if result is None:
            continue
        unknown, reason = result
        refusals.append(
            Refusal(
                rule=rule.name,
                check=rule.check,
                unknown=unknown,
                message=f"precondition {rule.name} ({rule.check}) refused the start: {reason}",
            )
        )
    return Verdict(tuple(refusals))


# ----------------------------------------------------------------------------------------------
# Unattended runs and the reporter rule


def is_unattended(mode: str, actor: str) -> bool:
    """A run is unattended when its mode is ``headless`` or its actor is an ``auto:`` actor."""
    return mode == "headless" or actor.startswith("auto:")


def validate_trusted_authors(board: str, raw: Any) -> None:
    """Load-time rules of ``boards.<board>.trusted_authors``: a list of account ids, or exactly
    ``["*"]``; the wildcard cannot be combined with other elements."""
    where = f"boards.{board}.trusted_authors"
    if not isinstance(raw, list) or len(raw) > _MAX_TRUSTED:
        raise _fail(where, f"expected a list of at most {_MAX_TRUSTED} account ids")
    for i, item in enumerate(raw):
        if not isinstance(item, str) or not 1 <= len(item) <= 256:
            raise _fail(f"{where}[{i}]", "expected 1 to 256 characters")
    if WILDCARD in raw and len(raw) > 1:
        raise _fail(where, '["*"] cannot be combined with other elements')


def reporter_trusted(
    reporter_id: object, me_id: str | None, trusted_authors: Sequence[object]
) -> bool:
    """Unattended runs (b): the reporter is the user's own account or in ``trusted_authors``
    (exact comparison of ``account_id``); exactly ``["*"]`` trusts any reporter, a null one
    included. A ``*`` combined with other entries is not a wildcard and matches no account. A
    null or empty id matches nothing else, so an unknown own account trusts nobody."""
    if list(trusted_authors) == [WILDCARD]:
        return True
    if not isinstance(reporter_id, str) or not reporter_id:
        return False
    if me_id and reporter_id == me_id:
        return True
    return any(isinstance(t, str) and t != WILDCARD and t == reporter_id for t in trusted_authors)
