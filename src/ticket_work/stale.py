"""Sync step 9, Stale flags: what is judged from stored facts (docs/interface.md: Stale and
diverged work). Pure of ticket-queue and forgectl calls; ``sync.Sync._stale`` supplies the claim
listing and the lease and writes the results.

* ``pr_holds``: ``pr_idle``, ``pr_closed_unmerged`` and ``superseded`` from the link facts the Read
  step stored. They are level-triggered: every run recomputes them, a ``Hold`` sets the reason and
  ``None`` clears it. A link whose facts cannot be read makes the answer ``None`` ("not known"):
  nothing is set and nothing is cleared, because that pull request might be open.
* ``divergence``: the reason a ticket diverged, or ``None``. It needs a definitive answer: a claim
  state that is not in the listing, a listing that was incomplete, a status that cannot be
  compared, a rule that may still be due or a pull request that may have merged all give ``None``.

Staleness never transitions a ticket, never tears down a worktree and never closes a pull
request: this module has no write.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from typing import Any, Final
from urllib.parse import urlsplit

from . import attention, rulestep, statusmap, workstore
from .attention import Hold, PrView
from .claims import Entry
from .prlist import parse_ts

PR_STATES: Final = ("open", "closed", "merged")
# The number of a pull request as the stored url shows it: ``<repo>#12`` (what forgectl prints),
# or the path of a web url (``/pull/12``, ``/merge_requests/12``).
# ``\Z``, not ``$``: a trailing newline is no number
_NUMBER_RE: Final = re.compile(r"(?:#|/pull/|/merge_requests/)([0-9]{1,9})/?\Z")
MAX_VIEWS: Final = 200


def _facts(text: object) -> dict[str, Any] | None:
    if not isinstance(text, str):
        return None
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None  # pyright: ignore[reportUnknownVariableType]


def pr_number(url: object) -> int | None:
    """The number of a pull request from its stored url, ``None`` when it does not show one."""
    if not isinstance(url, str) or len(url) > 512:
        return None
    if any(c.isspace() or not c.isprintable() for c in url):
        return None  # urlsplit would drop a newline silently, ``\Z`` alone does not see the rest
    # a web url shows its number in the path only (a query or a fragment may carry anything,
    # ``?a=/pull/9``); the forgectl form ``<repo>#12`` has no scheme and its ``#`` is the number
    if "://" in url:
        try:
            path = urlsplit(url).path
        except ValueError:
            return None
    else:
        path = url.split("?", 1)[0]
    found = _NUMBER_RE.search(path)
    return int(found.group(1)) if found is not None else None


def pr_views(rows: Iterable[sqlite3.Row]) -> list[PrView] | None:
    """The ``PrView`` of every ``linked`` link (a ``missing``, candidate or ignored link is no
    pull request of the item here, as for the events), or ``None`` when one of them has facts
    that cannot be read: the pull request might be open, so no flag may change.

    ``created`` carries the order of two pull requests of one repository: their numbers
    (zero-padded so that the text compares as the number does). A forge numbers the pull requests
    of a repository in the order they were created; a link whose url shows no number has no
    order and never pairs (the narrower reading)."""
    views: list[PrView] = []
    for row in rows:
        if row["state"] != "linked":
            continue
        facts = _facts(row["facts"])
        state = facts.get("state") if facts is not None else None
        if facts is None or not isinstance(state, str) or state not in PR_STATES:
            return None
        base = facts.get("base_ref")
        activity = parse_ts(facts.get("activity_at")) or parse_ts(facts.get("updated_at"))
        number = pr_number(row["url"])
        views.append(
            PrView(
                pr_id=str(row["pr_id"]),
                state=state,
                counts=bool(row["counts"]),
                repo=row["repo_id"] if isinstance(row["repo_id"], str) else None,
                base_ref=base if isinstance(base, str) and base else None,
                created=f"{number:09d}" if number is not None else None,
                activity_at=activity,
            )
        )
        if len(views) > MAX_VIEWS:
            return None
    return views


def pr_holds(
    rows: Iterable[sqlite3.Row], now: datetime, idle_after: timedelta
) -> dict[str, Hold | None] | None:
    """The three pull request flags for one item, ``None`` when they cannot be judged."""
    views = pr_views(rows)
    if views is None:
        return None
    return {
        "pr_idle": attention.pr_idle(views, now, idle_after),
        "pr_closed_unmerged": attention.pr_closed_unmerged(views),
        "superseded": attention.superseded(views),
    }


def merge_possible(rows: Iterable[sqlite3.Row]) -> bool:
    """Whether a counting pull request of the item is merged in the stored facts, or may be (a
    linked pull request whose facts cannot be read)."""
    for row in rows:
        if row["state"] != "linked" or not bool(row["counts"]):
            continue
        facts = _facts(row["facts"])
        state = facts.get("state") if facts is not None else None
        if state == "merged" or not isinstance(state, str) or state not in PR_STATES:
            return True
    return False


def rule_due(
    conn: sqlite3.Connection,
    item: sqlite3.Row,
    config: Mapping[str, Any],
    inputs: rulestep.StepInputs,
    live_status: str | None,
) -> bool:
    """Whether an event with a rule (not ``confirm: never``) is still due for ``item``: the rules
    step would evaluate it again (``statusmap.needs_reevaluation`` against ``live_status``, the
    ticket's status as the claim listing shows it), and a ticket that someone moved is not news
    until it has. An event that is final, or that retries only when the rule or the status changes
    and neither did (``from_mismatch``, ``vetoed``, ``failed``), is not due. A board that left the
    configuration cannot be judged, which counts as due."""
    boards = config["boards"]
    name = str(item["board"] or "")
    if name not in boards:
        return True
    smap = statusmap.status_map_from_config(
        name, boards[name].get("status_map") or {}, config["defaults"]["confirm"]
    )
    work_id = str(item["id"])
    derived = rulestep.derive(conn, item, inputs, rulestep.attention_codes(conn, work_id))
    if not derived.agent_known:
        return True  # the agent events are invisible (the Agents step failed): one may be due
    for event in derived.all:
        rule = smap.active(event.name)
        if rule is None:
            continue
        row = workstore.load_event(conn, work_id, event.name, event.key)
        if row is None or row["outcome"] is None:
            return True
        stored = statusmap.StoredEvent(
            str(row["outcome"]), row["reason"], row["rule_hash"], row["seen_status"]
        )
        if statusmap.needs_reevaluation(stored, statusmap.rule_hash(rule), live_status):
            return True
    return False


def same_status(left: str, right: str) -> bool:
    """Two names of one status: case and surrounding blanks do not tell them apart (as ``start``
    compares the live status with the rule's)."""
    return left.strip().casefold() == right.strip().casefold()


def divergence(
    item: sqlite3.Row,
    entry: Entry | None,
    rows: Iterable[sqlite3.Row],
    *,
    account: str | None,
    due: bool,
) -> str | None:
    """The reason the ticket of ``item`` diverged (``gone``, ``reassigned``, ``done``), or ``None``.

    ``entry`` is the item's claim in a complete listing (``None``: no entry, nothing is judged, a
    lapsed claim is the Claims step's). ``account`` is the account of the user on the item's site
    (``None`` when it could not be read); ``due`` says that a rule is still due
    (``rule_due``). Rules, from the interface: ``gone`` always; ``reassigned`` while the item's
    ``start_assignee`` is null or the account (a ticket that a colleague held at start is never
    reassigned); ``done`` only when the ticket's status differs from ``last_written_status``, no
    counting pull request merged and no rule is still due."""
    if entry is None or entry.hidden or entry.state is None:
        return None
    if entry.state == "gone":
        return "gone"
    if entry.state == "reassigned":
        start = item["start_assignee"]
        if start is None:
            return "reassigned"
        return "reassigned" if account is not None and account == start else None
    if entry.state == "done":
        written = item["last_written_status"]
        if entry.ticket_status is None or (
            isinstance(written, str) and same_status(entry.ticket_status, written)
        ):
            return None
        if due or merge_possible(rows):
            return None
        return "done"
    return None
