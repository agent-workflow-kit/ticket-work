"""Reading forgectl's pull request output: the list items of ``prs``, the object of ``show`` and the
idle signal of ``snapshot --no-bodies`` (docs/interface.md, Discovery and read).

Everything here is untrusted forge output (titles, branch names, ids). Pure: no I/O. A value that
does not fit the closed grammar makes the whole answer ``BadOutput`` (a caller treats it as a
failed lower call and keeps its old state); the body and the labels are never read. The title
and the author login are read only for the linking tiers (#35): the title is cut and never stored,
printed or passed on, and the login is compared with the login of ``forgectl whoami``. Ids and
display strings are checked against the
grammars of ``schemas/defs.json`` because they later reach argv (``show <pr>``) and the store.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

from . import durations

MAX_ITEMS: Final = 5000
MAX_SNAPSHOT_ENTRIES: Final = 5000
STATES: Final = frozenset({"open", "closed", "merged"})
PR_REF_RE: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/#@+=,%~-]{0,1022}")
PR_ID_RE: Final = re.compile(r"[A-Za-z0-9:/_=-]{1,128}")
REPO_RE: Final = re.compile(r"[A-Za-z0-9._:/#@+=,-]{1,256}")
BRANCH_RE: Final = re.compile(r"[A-Za-z0-9._/@+-]{1,255}")
LOGIN_RE: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@+\[\]-]{0,127}")
MAX_TITLE: Final = 2048
SHA_RE: Final = re.compile(r"[0-9a-f]{7,64}")
_TS_RE: Final = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:(?:[0-5][0-9]|60)(?:\.[0-9]{1,9})?(?:[Zz]|[+-][0-9]{2}:[0-9]{2})"
)


class BadOutput(Exception):
    """An answer that does not have the shape the pinned schema promises."""


def parse_ts(value: object) -> datetime | None:
    """An RFC 3339 timestamp (``Z`` or an offset, optional fraction, lower-case ``t``/``z`` and the
    leap second ``:60`` accepted as the pinned ``ts`` pattern allows them) as UTC, else ``None``."""
    if not isinstance(value, str) or len(value) > 40 or _TS_RE.fullmatch(value) is None:
        return None
    text = value.upper()
    if text[17:19] == "60":  # a leap second counts as the last second of the minute
        text = f"{text[:17]}59{text[19:]}"
    if "." in text:  # datetime.fromisoformat takes at most 6 fraction digits on 3.10
        head, _, tail = text.partition(".")
        digits = re.match(r"[0-9]+", tail)
        assert digits is not None
        text = f"{head}.{digits.group(0)[:6]}{tail[digits.end() :]}"
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return moment.astimezone(UTC) if moment.tzinfo else None
    except (ValueError, OverflowError):
        return None


def norm_ts(value: object) -> str | None:
    """The store's timestamp form of ``value``, or ``None`` (also for a year before 1970)."""
    moment = parse_ts(value)
    if moment is None or moment.year < 1970:  # a stored timestamp is zero-padded and sane
        return None
    return durations.format_ts(moment)


def _obj(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, dict) else {}  # pyright: ignore[reportUnknownVariableType]


def _matching(value: object, pattern: re.Pattern[str]) -> str | None:
    return value if isinstance(value, str) and pattern.fullmatch(value) is not None else None


@dataclass(frozen=True)
class PrItem:
    """The checked fields of one pull request (a list item or a ``show`` object).

    ``is_fork`` is ``None`` when the forge did not say; the facts treat that as a fork (the
    conservative reading: a pull request not known to be in the repository itself never counts).
    """

    pr: str
    pr_id: str
    repo: str
    repo_id: str
    state: str
    draft: bool
    head_ref: str | None
    head_sha: str | None
    base_ref: str | None
    is_fork: bool | None
    created_at: str | None
    updated_at: str
    merged_head_sha: str | None = None
    title: str | None = None  # untrusted text, cut to ``MAX_TITLE``; only matched against keys
    author: str | None = None  # the login of the author when it fits ``LOGIN_RE``
    merged_at: str | None = None


def parse_item(raw: object) -> PrItem:
    if not isinstance(raw, dict):
        raise BadOutput("a pull request entry is not an object")
    data: Mapping[str, Any] = raw  # pyright: ignore[reportUnknownVariableType]
    pr = _matching(data.get("pr"), PR_REF_RE)
    pr_id = _matching(data.get("pr_id"), PR_ID_RE)
    repo = _matching(data.get("repo"), REPO_RE)
    repo_id = _matching(data.get("repo_id"), REPO_RE)
    state = data.get("state")
    updated = norm_ts(data.get("updated_at"))
    if pr is None or pr_id is None or repo is None or repo_id is None:
        raise BadOutput("a pull request entry has no usable id or repository")
    if state not in STATES or updated is None:
        raise BadOutput("a pull request entry has no usable state or update time")
    draft = data.get("draft")
    head, base = _obj(data.get("head")), _obj(data.get("base"))
    fork = head.get("is_fork")
    merged_sha = data.get("merged_head_sha")
    title = data.get("title")
    return PrItem(
        pr=pr,
        pr_id=pr_id,
        repo=repo,
        repo_id=repo_id,
        state=str(state),
        draft=draft is True,
        head_ref=_matching(head.get("ref"), BRANCH_RE),
        head_sha=_matching(head.get("sha"), SHA_RE),
        base_ref=_matching(base.get("ref"), BRANCH_RE),
        is_fork=fork if isinstance(fork, bool) else None,
        created_at=norm_ts(data.get("created_at")),
        updated_at=updated,
        merged_head_sha=_matching(merged_sha, SHA_RE),
        title=title[:MAX_TITLE] if isinstance(title, str) else None,
        author=_matching(_obj(data.get("author")).get("login"), LOGIN_RE),
        merged_at=norm_ts(data.get("merged_at")),
    )


@dataclass(frozen=True)
class Listing:
    items: tuple[PrItem, ...]
    complete: bool


def parse_listing(data: object) -> Listing:
    """The ``prs`` object (exit 0, or exit 12 ``partial_results``)."""
    if not isinstance(data, dict):
        raise BadOutput("prs did not print an object")
    body: Mapping[str, Any] = data  # pyright: ignore[reportUnknownVariableType]
    raw = body.get("items")
    complete = body.get("complete")
    if not isinstance(raw, list) or not isinstance(complete, bool):
        raise BadOutput("prs printed no items list or no complete flag")
    entries: list[Any] = raw  # pyright: ignore[reportUnknownVariableType]
    if len(entries) > MAX_ITEMS:
        raise BadOutput("prs printed too many items")
    return Listing(tuple(parse_item(e) for e in entries), complete)


def parse_show(data: object) -> PrItem:
    return parse_item(data)


def facts_of(item: PrItem, *, activity_at: str | None) -> dict[str, Any]:
    """The closed ``link_facts`` object (``schemas/defs.json``)."""
    return {
        "state": item.state,
        "draft": item.draft,
        "head_sha": item.head_sha,
        "head_ref": item.head_ref,
        "base_ref": item.base_ref,
        "is_fork": item.is_fork is not False,
        "merged_head_sha": item.merged_head_sha if item.state == "merged" else None,
        "updated_at": item.updated_at,
        "activity_at": activity_at,
    }


def newest_activity(data: object) -> datetime | None:
    """The newest of ``head.pushed_at``, ``reviews[].submitted_at`` and ``ci.checks[].finished_at``
    of a ``snapshot --no-bodies`` object; null and unreadable values are ignored. ``BadOutput`` when
    the answer is not an object."""
    if not isinstance(data, dict):
        raise BadOutput("snapshot did not print an object")
    body: Mapping[str, Any] = data  # pyright: ignore[reportUnknownVariableType]
    found: list[datetime] = []
    head = parse_ts(_obj(body.get("head")).get("pushed_at"))
    if head is not None:
        found.append(head)
    for key, inner, field_name in (
        ("reviews", None, "submitted_at"),
        ("ci", "checks", "finished_at"),
    ):
        holder: Any = body.get(key)
        entries: Any = _obj(holder).get(inner) if inner is not None else holder
        if isinstance(entries, list):
            for entry in entries[:MAX_SNAPSHOT_ENTRIES]:  # pyright: ignore[reportUnknownVariableType]
                moment = parse_ts(_obj(entry).get(field_name))
                if moment is not None:
                    found.append(moment)
    return max(found) if found else None
