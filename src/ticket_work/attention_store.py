"""Store writers for the attention set (rules: ``attention``; docs/interface.md, Attention reasons).

Every writer takes the connection of a ``store.transaction(lease)`` the caller holds (it refuses to
run outside a transaction), so the attention column, the ``updated`` time and the ``post-attention``
outbox row commit together or not at all. All writers are idempotent: setting a reason that is set
(same detail) or clearing one that is not set changes nothing and fires nothing.

The stored value is the JSON list ``[{reason, detail, since}]`` ordered by ``since`` then by the
reason's place in ``attention.REASONS``. A reason that only changes its detail keeps its ``since``
and fires no hook; ``candidate_link`` fires once for every added ``pr_id``.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from . import attention as rules
from . import outbox
from .attention import AttentionError, Hold, Trigger
from .hook_payloads import WorkRef, build_payload
from .statedir import StateError

ADDED: Final = "added"
UPDATED: Final = "updated"  # the detail changed; the reason was already set
UNCHANGED: Final = "unchanged"
SKIPPED: Final = "skipped"  # the item's phase does not allow the reason


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _corrupt() -> StateError:
    return StateError("state_corrupt", "a work item's attention value is not valid")


def _require_transaction(conn: sqlite3.Connection) -> None:
    if not conn.in_transaction:
        raise AttentionError("no_transaction", "attention is written inside a store transaction")


def _load(conn: sqlite3.Connection, work_id: str) -> tuple[sqlite3.Row | tuple[Any, ...], list]:
    row = conn.execute(
        "SELECT id, site, key, board, repo, phase, attention FROM work_items WHERE id = ?",
        (work_id,),
    ).fetchone()
    if row is None:
        raise AttentionError("no_such_item", "no such work item")
    try:
        entries = json.loads(row[6])
    except (TypeError, ValueError) as exc:
        raise _corrupt() from exc
    if not isinstance(entries, list):
        raise _corrupt()
    for entry in entries:
        if not (
            isinstance(entry, dict)
            and isinstance(entry.get("reason"), str)
            and isinstance(entry.get("since"), str)
            and (entry.get("detail") is None or isinstance(entry.get("detail"), dict))
        ):
            raise _corrupt()
    return row, entries


def _order(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    place = {r: i for i, r in enumerate(rules.REASONS)}
    return sorted(
        entries, key=lambda e: (e["since"], place.get(e["reason"], len(place)), e["reason"])
    )


def _save(conn: sqlite3.Connection, work_id: str, entries: list[dict[str, Any]], now: str) -> None:
    text = json.dumps(
        [
            {"reason": e["reason"], "detail": e["detail"], "since": e["since"]}
            for e in _order(entries)
        ],
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )
    conn.execute(
        "UPDATE work_items SET attention = ?, updated = ? WHERE id = ?", (text, now, work_id)
    )


def read(conn: sqlite3.Connection, work_id: str) -> list[dict[str, Any]]:
    """The stored entries of an item, in stored order."""
    return _load(conn, work_id)[1]


def _fire(
    conn: sqlite3.Connection,
    row: Any,
    reason: str,
    actor: str,
    state_dir: Path | None,
) -> None:
    ref = WorkRef(
        work_id=row[0],
        repo=row[4],
        board=row[3],
        site=row[1],
        key=row[2],
        phase=row[5],
        actor=actor,
    )
    payload = build_payload("post-attention", ref, reason=reason, dedupe_key=f"{row[0]}:{reason}")
    outbox.enqueue(conn, "post-attention", payload, state_dir=state_dir)


def _fires(entries: list[dict[str, Any]], reason: str, clean: dict[str, Any] | None) -> int:
    """How many ``post-attention`` events setting ``reason`` to ``clean`` fires on ``entries``."""
    current = next((e for e in entries if e["reason"] == reason), None)
    if current is not None and current["detail"] == clean:
        return 0
    if reason == "candidate_link":
        before = set((current["detail"] or {}).get("pr_ids", ())) if current else set()
        return len(set((clean or {}).get("pr_ids", ())) - before)
    return 1 if current is None else 0


def _require_hook_fields(row: Any) -> None:
    if row[4] is None:
        raise AttentionError("no_repo", "the work item has no repository, so no hook can fire")
    if row[3] is None:
        raise AttentionError("no_board", "the work item has no board, so no hook can fire")


def set_attention(
    conn: sqlite3.Connection,
    work_id: str,
    reason: str,
    detail: object = None,
    *,
    actor: str,
    now: str | None = None,
    state_dir: Path | None = None,
) -> str:
    """Set ``reason``; returns ``ADDED``, ``UPDATED``, ``UNCHANGED`` or ``SKIPPED``.

    Added: the entry is stored with ``since`` and one ``post-attention`` event is enqueued (one
    per added ``pr_id`` for ``candidate_link``). Already set with another detail: the detail is
    replaced, ``since`` stays, nothing fires (``candidate_link``: one event per ``pr_id`` newly in
    the detail). Same detail: nothing. An item with no repository or board cannot fire the hook:
    a set that would fire raises ``AttentionError`` (``no_repo``, ``no_board``) before any write."""
    _require_transaction(conn)
    rules.check_reason(reason)
    clean = rules.clean_detail(reason, detail)
    row, entries = _load(conn, work_id)
    if not rules.allowed_in_phase(reason, row[5]):
        return SKIPPED
    if _fires(entries, reason, clean):
        _require_hook_fields(row)
    stamp = now or _now()
    current = next((e for e in entries if e["reason"] == reason), None)
    if current is not None and current["detail"] == clean:
        return UNCHANGED
    if current is None:
        entries.append({"reason": reason, "detail": clean, "since": stamp})
        fires = len(clean["pr_ids"]) if reason == "candidate_link" and clean else 1
        result = ADDED
    else:
        before = set((current["detail"] or {}).get("pr_ids", ()))
        current["detail"] = clean
        fires = (
            len(set((clean or {}).get("pr_ids", ())) - before) if reason == "candidate_link" else 0
        )
        result = UPDATED
    _save(conn, work_id, entries, stamp)
    for _ in range(fires):
        _fire(conn, row, reason, actor, state_dir)
    return result


def clear_attention(
    conn: sqlite3.Connection, work_id: str, reason: str, *, now: str | None = None
) -> bool:
    """Clear ``reason``; ``True`` when it was set."""
    _require_transaction(conn)
    rules.check_reason(reason)
    _, entries = _load(conn, work_id)
    kept = [e for e in entries if e["reason"] != reason]
    if len(kept) == len(entries):
        return False
    _save(conn, work_id, kept, now or _now())
    return True


def clear_on(
    conn: sqlite3.Connection, work_id: str, trigger: Trigger, *, now: str | None = None
) -> tuple[str, ...]:
    """Clear every reason ``trigger`` clears; returns the ones that were set."""
    _require_transaction(conn)
    _, entries = _load(conn, work_id)
    gone = tuple(r for r in rules.cleared_by(trigger) if any(e["reason"] == r for e in entries))
    if gone:
        kept = [e for e in entries if e["reason"] not in gone]
        _save(conn, work_id, kept, now or _now())
    return gone


def reconcile(
    conn: sqlite3.Connection,
    work_id: str,
    holds: Mapping[str, Hold | None],
    *,
    actor: str,
    now: str | None = None,
    state_dir: Path | None = None,
) -> dict[str, str]:
    """Bring the listed reasons in line with ``holds`` (a ``Hold`` sets, ``None`` clears), in
    ``REASONS`` order; reasons not listed are untouched. Returns ``{reason: outcome}`` for the
    ones that changed (``added``, ``updated``, ``cleared``)."""
    _require_transaction(conn)
    ordered = rules.holds_sorted(holds)
    row, entries = _load(conn, work_id)
    for reason, hold in ordered:  # refuse before the first write
        if hold is not None and rules.allowed_in_phase(reason, row[5]):
            if _fires(entries, reason, rules.clean_detail(reason, hold.detail)):
                _require_hook_fields(row)
    changed: dict[str, str] = {}
    for reason, hold in ordered:
        if hold is None:
            if clear_attention(conn, work_id, reason, now=now):
                changed[reason] = "cleared"
            continue
        result = set_attention(
            conn, work_id, reason, hold.detail, actor=actor, now=now, state_dir=state_dir
        )
        if result in (ADDED, UPDATED):
            changed[reason] = result
    return changed
