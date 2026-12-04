"""Board rules: the ticket to repository mapping and the deterministic branch name.

docs/interface.md (Ticket to repository and branch) is normative. This module is pure: no I/O,
no subprocess, no clock. Ticket text (the title, labels, the issue type) is untrusted; the only
ticket text that reaches a branch name is the slug, and the slug is built from ``a-z0-9`` tokens
only (see ``slug_from_title``).
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .config import ConfigError

MATCH_KEYS = ("label", "project", "epic", "issue_type")
SLUG_LIMIT = 40
EMPTY_SLUG = "ticket"
DEFAULT_BRANCH_TYPE = "feat"

_NON_SLUG = re.compile(r"[^a-z0-9]+")
_BRANCH_TYPE_RE = re.compile(r"[a-z][a-z0-9-]{0,19}")
# The schema caps and patterns of boards.<name>.repos (schemas/config.json), enforced again here.
MAX_RULES = 256
_MATCH_LIMITS = {"label": 256, "project": 64, "epic": 64, "issue_type": 128}
_REPO_ID_RE = re.compile(r"[A-Za-z0-9._:/#@+=,-]{1,256}")
_BASE_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._/@+-]{0,254}")
_BASE_FORBIDDEN = ("..", "@{", "//")
# What a ticket key may contain to be placed in a branch name. The key grammar itself is the
# key matcher's concern (TODO(#12)); this is only the branch-safety floor: no `/`, `.`, `@`,
# whitespace, control characters or leading dash can pass.
_BRANCH_KEY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")


@dataclass(frozen=True)
class RepoRule:
    """One ordered repository rule: ``match`` keys are ANDed, an empty ``match`` always matches."""

    repo: str
    base: str
    label: str | None = None
    project: str | None = None
    epic: str | None = None
    issue_type: str | None = None


@dataclass(frozen=True)
class TicketFacts:
    """The ticket facts the rules read. ``epic`` is the epic's key, not its title."""

    key: str
    labels: Sequence[str] = ()
    epic: str | None = None
    issue_type: str | None = None


def rules_from_config(board: str, raw: Any) -> tuple[RepoRule, ...]:
    """Build the ordered rules of ``boards.<board>.repos`` (already schema-validated; this is a
    second, defensive check that raises ``ConfigError`` naming the key)."""
    where = f"boards.{board}.repos"
    if not isinstance(raw, list) or not raw or len(raw) > MAX_RULES:
        raise ConfigError(f"{where}: expected a list of 1 to {MAX_RULES} rules", key=where)
    rules: list[RepoRule] = []
    for index, entry in enumerate(raw):
        at = f"{where}[{index}]"
        if not isinstance(entry, Mapping) or set(entry) != {"match", "repo", "base"}:
            raise ConfigError(f"{at}: expected exactly match, repo and base", key=at)
        match = entry["match"]
        if not isinstance(match, Mapping) or not set(match) <= set(MATCH_KEYS):
            raise ConfigError(f"{at}.match: unknown or malformed match", key=f"{at}.match")
        for name, value in match.items():
            if not isinstance(value, str) or not 0 < len(value) <= _MATCH_LIMITS[name]:
                raise ConfigError(
                    f"{at}.match.{name}: expected 1 to {_MATCH_LIMITS[name]} characters",
                    key=f"{at}.match.{name}",
                )
        repo, base = entry["repo"], entry["base"]
        if not isinstance(repo, str) or not _REPO_ID_RE.fullmatch(repo):
            raise ConfigError(f"{at}.repo: not a repository id", key=f"{at}.repo")
        if not _safe_base(base):
            raise ConfigError(f"{at}.base: not a safe branch name", key=f"{at}.base")
        rules.append(RepoRule(repo=entry["repo"], base=entry["base"], **dict(match)))
    return tuple(rules)


def _safe_base(base: object) -> bool:
    """A base branch usable as a later git argument: no leading ``-`` or ``.``, no ``..``, ``@{``
    or ``//``, no trailing ``/`` or ``.`` and no ``.lock`` ending."""
    return (
        isinstance(base, str)
        and _BASE_RE.fullmatch(base) is not None
        and not any(bad in base for bad in _BASE_FORBIDDEN)
        and not base.endswith(("/", ".", ".lock"))
    )


def _project_of(key: str) -> str | None:
    """The key prefix before the first ``-``; a key without one has no project."""
    prefix, sep, _ = key.partition("-")
    return prefix.lower() if sep and prefix else None


def rule_matches(rule: RepoRule, ticket: TicketFacts) -> bool:
    """Every given ``match`` key must hold; a ticket fact that is absent never matches a key."""
    if rule.label is not None:
        wanted = rule.label.lower()
        labels = ticket.labels
        if labels is None:
            labels = ()
        elif isinstance(labels, str):
            labels = (labels,)
        if not any(isinstance(label, str) and label.lower() == wanted for label in labels):
            return False
    if rule.project is not None and _project_of(ticket.key) != rule.project.lower():
        return False
    if rule.epic is not None and ticket.epic != rule.epic:
        return False
    return rule.issue_type is None or (
        ticket.issue_type is not None and ticket.issue_type.lower() == rule.issue_type.lower()
    )


def resolve_repo(rules: Iterable[RepoRule], ticket: TicketFacts) -> RepoRule | None:
    """The first matching rule, or ``None`` (the caller refuses with ``unmapped``,
    ``details.why: no_rule``)."""
    for rule in rules:
        if rule_matches(rule, ticket):
            return rule
    return None


def slug_from_title(title: str) -> str:
    """The key-free slug of a title (docs/interface.md, Branch).

    NFKD-normalized, ASCII only, lower-case; runs outside ``a-z0-9`` become one ``-``; split on
    ``-``; every all-digit token is dropped together with the token before it in the token
    sequence (a token already dropped as such a partner still counts as that token); tokens are
    kept whole while the joined string stays within 40 characters (a first token longer than 40
    is cut to 40, and if the cut leaves an all-digit token it is dropped too); ``ticket`` when
    nothing is left. The output never holds an all-digit token,
    so no ``letters-digits`` key-like pair can appear.
    """
    ascii_text = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode("ascii")
    tokens = [t for t in _NON_SLUG.sub("-", ascii_text.lower()).split("-") if t]
    dropped = [False] * len(tokens)
    for i, token in enumerate(tokens):
        if token.isdigit():
            dropped[i] = True
            if i > 0:
                dropped[i - 1] = True
    kept: list[str] = []
    length = 0
    for token, drop in zip(tokens, dropped, strict=True):
        if drop:
            continue
        if not kept:
            token = token[:SLUG_LIMIT]
            if token.isdigit():
                continue
            kept.append(token)
            length = len(token)
            continue
        if length + 1 + len(token) > SLUG_LIMIT:
            break
        kept.append(token)
        length += 1 + len(token)
    return "-".join(kept).strip("-") or EMPTY_SLUG


def branch_type(types: Mapping[str, str] | None, issue_type: str | None) -> str:
    """The branch type of an issue type from ``boards.<name>.branch.types``: an exact key, then
    a case-insensitive one (keys in sorted order), then the ``default`` entry, then ``feat``. A
    key named ``default`` in any case is never matched as an issue type; only the lowercase
    ``default`` entry is the fallback."""
    table = dict(types or {})
    if not all(isinstance(k, str) and isinstance(v, str) for k, v in table.items()):
        raise ConfigError("branch.types: keys and values must be strings", key="branch.types")
    chosen: str | None = None
    if issue_type is not None and issue_type.lower() != "default":
        if issue_type in table:
            chosen = table[issue_type]
        else:
            folded = issue_type.lower()
            for name in sorted(table):
                if name.lower() == folded:
                    chosen = table[name]
                    break
    if chosen is None:
        chosen = table.get("default", DEFAULT_BRANCH_TYPE)
    if not isinstance(chosen, str) or not _BRANCH_TYPE_RE.fullmatch(chosen):
        raise ConfigError("branch type does not match ^[a-z][a-z0-9-]{0,19}$", key="branch.types")
    return chosen


def branch_name(
    key: str,
    title: str,
    issue_type: str | None = None,
    types: Mapping[str, str] | None = None,
) -> str:
    """``<type>/<KEY>-<slug>``. ``key`` is the canonical key of the ticket; it appears as a whole
    token, and nothing but the slug of ``title`` follows it."""
    if not _BRANCH_KEY_RE.fullmatch(key):
        raise ValueError("ticket key is not usable in a branch name")
    return f"{branch_type(types, issue_type)}/{key}-{slug_from_title(title)}"
