"""The content of the detail pane of ``browse`` (docs/design/browse-tui.md, Detail pane): the
output of ``show`` as five sections (Facts, Pull requests, Attention, Pending, and Events with the
last report). The pane first paints from the list row, then from the ``show`` object read in a
worker; both go through the one output sanitizer, and a field of the wrong type is skipped, never
an error (a newer store may carry anything). No Textual import, no store access, no clock.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from itertools import islice
from typing import Any

from ..sanitize import sanitize_text

TEXT_LIMIT = 512
LINE_LIMIT = 1024
EVENTS_SHOWN = 20
REPORT_LINES = 20
REPORT_CHARS = 4096
JSON_DEPTH = 4
JSON_ENTRIES = 20
READING = "reading detail..."
TITLES = ("Facts", "Pull requests", "Attention", "Pending", "Events")


@dataclass(frozen=True)
class Section:
    title: str
    lines: list[str]


def _scalar(value: object) -> str:
    """The text of a field: a string, or a number as it prints; any other type is skipped."""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)[:64]
    return ""


def _clean(value: object, limit: int = TEXT_LIMIT) -> str:
    return sanitize_text(_scalar(value), limit=limit)


def _map(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _entries(value: object) -> list[Mapping[str, Any]]:
    return [v for v in value if isinstance(v, Mapping)] if isinstance(value, list) else []


def _field(label: str, value: object) -> str | None:
    text = _clean(value)
    return f"{label}: {text}" if text else None


def _bounded(value: object, depth: int = 0) -> object:
    """A copy of a JSON value cut to a few levels and entries, strings and numbers (what is
    unexpected, or deeper, is left out), so the work never grows with a hostile value."""
    if isinstance(value, str):
        return value[:TEXT_LIMIT]
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    if isinstance(value, bool) or value is None:
        return value
    if depth >= JSON_DEPTH:
        return None
    if isinstance(value, Mapping):
        out: dict[str, object] = {}
        for key, inner in islice(value.items(), JSON_ENTRIES):
            if isinstance(key, str):
                out[key[:80]] = _bounded(inner, depth + 1)
        return out
    if isinstance(value, list):
        return [_bounded(inner, depth + 1) for inner in value[:JSON_ENTRIES]]
    return None


def _json(value: object) -> str:
    try:
        return _clean(json.dumps(_bounded(value), sort_keys=True))
    except (TypeError, ValueError):
        return ""


def _compact(lines: list[str | None]) -> list[str]:
    return [line for line in lines if line]


def _facts(row: Mapping[str, Any], item: Mapping[str, Any] | None) -> list[str]:
    source = item if item is not None else row
    job = _map(source.get("job"))
    agent = _map(source.get("agent"))
    claim = _map(source.get("claim"))
    cleanup = _map(source.get("cleanup"))
    job_text = ""
    if job:
        kind = "foreground" if job.get("foreground") is True else _clean(job.get("id"), 80)
        job_text = f"{kind} {_clean(job.get('status'), 80)}".strip()
    agent_text = ""
    if agent:
        agent_text = f"{_clean(agent.get('id'), 80)} {_clean(agent.get('status'), 80)}".strip()
        waiting = _clean(agent.get("needs_attention"), 80)
        if waiting:
            agent_text += f" attention={waiting}"
    claim_text = ""
    if claim:
        claim_text = (
            f"{_clean(claim.get('state'), 80)} renewed {_clean(claim.get('renewed_at'), 80)} "
            f"expires {_clean(claim.get('expires_at'), 80)}"
        )
    lease = source.get("lease_age_s")
    lease_text = f"{lease}s" if isinstance(lease, int) and not isinstance(lease, bool) else ""
    cleanup_text = ""
    if cleanup:
        cleanup_text = (
            f"teardown={_clean(cleanup.get('teardown'), 80)} "
            f"claim={_clean(cleanup.get('claim'), 80)}"
        )
    keys = source.get("requested_keys")
    requested = (
        ", ".join(k for k in (_clean(k, 80) for k in keys[:10]) if k)
        if isinstance(keys, list)
        else ""
    )
    return _compact(
        [
            _field("id", source.get("id")),
            _field("title", source.get("title")),
            _field("phase", source.get("phase")),
            _field("board", source.get("board")),
            _field("repo", source.get("repo")),
            _field("branch", source.get("branch")),
            _field("base", source.get("base")),
            _field("requested keys", requested),
            _field("job", job_text),
            _field("agent", agent_text),
            _field("claim", claim_text),
            _field("cleanup", cleanup_text),
            _field("merge wait", source.get("merge_wait")),
            _field("lease held for", lease_text),
            _field("created", source.get("created")),
            _field("updated", source.get("updated")),
        ]
    )


def _pull_requests(row: Mapping[str, Any], item: Mapping[str, Any] | None) -> list[str]:
    lines: list[str] = []
    if item is not None:
        for link in _entries(item.get("links")):
            facts = _map(link.get("facts"))
            counts = "true" if link.get("counts") is True else "false"
            lines.append(
                f"{_clean(link.get('pr'))} {_clean(link.get('state'), 80)} "
                f"tier={_clean(link.get('tier'), 80)} "
                f"pr={_clean(facts.get('state'), 80) or '-'} counts={counts}"
            )
    else:
        for pr in _entries(row.get("prs")):
            counts = "true" if pr.get("counts") is True else "false"
            state = "draft" if pr.get("draft") is True else _clean(pr.get("pr_state"), 80)
            lines.append(
                f"{_clean(pr.get('pr'))} {_clean(pr.get('link_state'), 80)} "
                f"pr={state or '-'} counts={counts}"
            )
    return lines or ["none"]


def _attention(row: Mapping[str, Any], item: Mapping[str, Any] | None) -> list[str]:
    lines: list[str] = []
    if item is not None:
        for entry in _entries(item.get("attention")):
            head = f"{_clean(entry.get('reason'), 120)} since {_clean(entry.get('since'), 80)}"
            extra = entry.get("detail")
            lines.append(head + (" " + _json(extra) if extra is not None else ""))
    else:
        names = row.get("attention")
        if isinstance(names, list):
            lines = [_clean(n, 120) for n in names]
    return [line for line in lines if line] or ["none"]


def _pending(row: Mapping[str, Any], item: Mapping[str, Any] | None) -> list[str]:
    lines: list[str] = []
    if item is not None:
        for record in _entries(item.get("pending_records")):
            lines.append(
                f"{_clean(record.get('id'), 80)} {_clean(record.get('action'), 80)} "
                f"{_clean(record.get('status'), 80)} expires {_clean(record.get('expires'), 80)}: "
                f"{_clean(record.get('summary'))}"
            )
    else:
        ids = row.get("pending")
        if isinstance(ids, list):
            lines = [_clean(i, 80) for i in ids]
    return [line for line in lines if line] or ["none"]


def _events(item: Mapping[str, Any] | None) -> list[str]:
    if item is None:
        return [READING]
    lines: list[str] = []
    report = item.get("last_report")
    if isinstance(report, Mapping):
        lines.append(f"last report: {_clean(report.get('status'), 120)}")
        summary = report.get("summary")
        body = sanitize_text(
            summary if isinstance(summary, str) else "", body=True, limit=REPORT_CHARS
        )
        pieces = body.split("\n")
        lines += ["  " + piece for piece in pieces[:REPORT_LINES]]
        if len(pieces) > REPORT_LINES:
            lines.append(f"  ... {len(pieces) - REPORT_LINES} more lines")
    events = _entries(item.get("events"))[:EVENTS_SHOWN]
    for event in events:
        reason = _clean(event.get("reason"), 120)
        lines.append(
            f"{_clean(event.get('ts'), 80)} {_clean(event.get('event'), 120)} "
            f"{_clean(event.get('event_key'), 120)} {_clean(event.get('outcome'), 80)}"
            + (f" ({reason})" if reason else "")
        )
    return lines or ["none"]


def sections(row: object, item: object) -> list[Section]:
    """The five sections for a list ``row`` and the ``show`` object ``item`` (``None`` while it is
    still being read: the list row paints alone)."""
    summary = _map(row)
    full = item if isinstance(item, Mapping) else None
    built = [
        _facts(summary, full) or ["none"],
        _pull_requests(summary, full),
        _attention(summary, full),
        _pending(summary, full),
        _events(full),
    ]
    # a line joins several fields: one last cut keeps every line bounded
    return [
        Section(title, [sanitize_text(line, limit=LINE_LIMIT) for line in lines])
        for title, lines in zip(TITLES, built, strict=True)
    ]
