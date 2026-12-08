"""Durations and timestamps for the read side: the clock, the config duration grammar and the
time grammar of ``export --since`` (docs/interface.md, export, prune and validate).

``now`` is the one clock of the read side, so a test replaces it in one place.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

_DURATION = re.compile(r"([0-9]{1,6})(ms|s|m|h|d|w)")
_SECONDS = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
_TS = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_RFC3339 = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,9})?(Z|[+-][0-9]{2}:[0-9]{2})"
)
_SINCE_DURATION = re.compile(r"([0-9]{1,4})([mhdw])")


def now() -> datetime:
    return datetime.now(UTC)


def format_ts(moment: datetime) -> str:
    """The store's timestamp form (UTC, to the second)."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def is_ts(value: object) -> bool:
    return isinstance(value, str) and _TS.fullmatch(value) is not None


def parse_duration(text: str) -> timedelta | None:
    """A config duration (``^[0-9]{1,6}(ms|s|m|h|d|w)$``), or ``None`` when ``text`` is not one."""
    match = _DURATION.fullmatch(text)
    if match is None:
        return None
    return timedelta(seconds=int(match.group(1)) * _SECONDS[match.group(2)])


def parse_since(text: str, *, at: datetime) -> datetime | None:
    """The time grammar of ``export --since``: an RFC 3339 timestamp with ``Z`` or an offset, a
    date ``YYYY-MM-DD`` (00:00 UTC) or a duration ``<n>m|h|d|w`` counted back from ``at``.
    ``None`` when ``text`` fits none of them."""
    match = _SINCE_DURATION.fullmatch(text)
    try:
        if match is not None:
            return at - timedelta(seconds=int(match.group(1)) * _SECONDS[match.group(2)])
        if _DATE.fullmatch(text):
            return datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=UTC)
        if _RFC3339.fullmatch(text):
            # the UTC conversion is where an extreme date with an offset overflows
            return datetime.fromisoformat(text).astimezone(UTC)
    except (ValueError, OverflowError):
        return None
    return None


def back_from(moment: datetime, age: timedelta) -> datetime | None:
    """``moment`` minus ``age``, or ``None`` when that is before the first representable date."""
    try:
        return moment - age
    except OverflowError:
        return None
