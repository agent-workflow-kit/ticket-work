"""The ticket key grammar and the whole-token key matcher.

docs/interface.md (Overview, PR linking, Branch) is normative. This module is pure: no I/O, no
subprocess, no clock. Keys, branch names and titles are untrusted text.

The grammar is ticketctl's: ``^[A-Z][A-Z0-9_]*-[0-9]+$``, at most 64 characters, printed
upper-case. A typed key may use any ASCII case; it is canonicalized with ``normalize_key``.

Matching is by whole token and never by a generic pattern. The question is always "does this
known key occur in this text", never "which keys occur in this text": a pattern such as
``[a-z]+-[0-9]+`` finds bogus keys inside longer tokens (``proj-12abc``) and inside slugs. The
known key is escaped and bounded by ``(?<![A-Za-z0-9_])`` and ``(?![A-Za-z0-9_])`` (``_`` is
part of the key grammar, so it is a token character; ``-``, ``.``, ``/`` and non-ASCII characters
are boundaries), compared
case-insensitively in ASCII only (the Kelvin sign and the long s must not fold into ``k`` and
``s``).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

MAX_KEY_LENGTH = 64

# ``fullmatch`` only: ``$`` would accept a trailing newline. ``[0-9]``, never ``\d``, which
# matches every Unicode decimal digit.
_KEY_RE = re.compile(r"[A-Z][A-Z0-9_]*-[0-9]+")
_TYPED_KEY_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*-[0-9]+")


def is_key(value: object) -> bool:
    """True for a canonical (upper-case) key of ticketctl's grammar."""
    return (
        isinstance(value, str)
        and len(value) <= MAX_KEY_LENGTH
        and _KEY_RE.fullmatch(value) is not None
    )


def normalize_key(value: object) -> str | None:
    """The canonical upper-case key of a typed key (ASCII case-insensitive), or ``None`` when it
    is not a key. No trimming: a key with surrounding whitespace is not a key."""
    if (
        not isinstance(value, str)
        or len(value) > MAX_KEY_LENGTH
        or _TYPED_KEY_RE.fullmatch(value) is None
    ):
        return None
    return value.upper()


def key_pattern(key: str) -> re.Pattern[str] | None:
    """The whole-token, case-insensitive pattern of one key, or ``None`` when ``key`` is not a
    key (an invalid key matches nothing)."""
    canonical = normalize_key(key)
    if canonical is None:
        return None
    return re.compile(
        rf"(?<![A-Za-z0-9_]){re.escape(canonical)}(?![A-Za-z0-9_])", re.IGNORECASE | re.ASCII
    )


def contains_key(text: object, key: str) -> bool:
    """True when ``key`` occurs in ``text`` as a whole token: not preceded and not followed by an
    ASCII letter, digit or ``_``. Case-insensitive. Used for ``head.ref`` and for titles."""
    if not isinstance(text, str) or not text:
        return False
    pattern = key_pattern(key)
    return pattern is not None and pattern.search(text) is not None


@dataclass(frozen=True)
class KeyMatch:
    """The result of matching a text against the keys of several work items.

    ``candidates`` is the sorted tuple of the ids of every work item whose keys occur. Exactly
    one candidate is a match (``item_id``); two or more are ambiguous and match nothing.
    """

    candidates: tuple[str, ...] = ()

    @property
    def item_id(self) -> str | None:
        return self.candidates[0] if len(self.candidates) == 1 else None

    @property
    def ambiguous(self) -> bool:
        return len(self.candidates) > 1


def match_work_items(text: object, items: Mapping[str, Iterable[str]]) -> KeyMatch:
    """Match ``text`` against active work items, given as ``{work id: every key of the item}``
    (its ``key`` and ``requested_keys``). Callers pass canonical keys; an invalid key can never
    match. An item matches when any one of its keys occurs as a whole token; several keys of one
    item are still one item. Two items that match make the text ambiguous: it belongs to none of
    them. Never raises: an item whose id is not a ``str``, or whose keys are not an iterable of
    keys (a bare ``str`` or ``None`` counts as no keys), is skipped."""
    if not isinstance(items, Mapping):
        return KeyMatch()
    found = sorted(
        item_id
        for item_id, keys in items.items()
        if isinstance(item_id, str)
        and not isinstance(keys, str | bytes)
        and isinstance(keys, Iterable)
        and any(contains_key(text, key) for key in keys)
    )
    return KeyMatch(candidates=tuple(found))
