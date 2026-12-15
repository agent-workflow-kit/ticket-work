"""The read side: ``list``, ``show`` and ``export`` (docs/interface.md, list and show; export,
prune and validate).

These commands read the store (or ``audit.jsonl``) only: they contact no other tool, run no hook,
take no lease and create nothing. A state directory with no database gives the empty result
(``list``, ``export``) or exit 10 (``show``). Human output passes every stored text through the
sanitizer; ``--json`` prints the raw values, which validate against ``schemas/``.

``CommandError`` is how a command asks the CLI for a non-zero exit with the error envelope;
``find_work_ids`` is the store half of the Lookup rule (the part that needs no other tool).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import stat
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, TextIO

from . import attention_store, durations, listquery, query
from .audit import AUDIT_FILE, MAX_RECORD_BYTES
from .keys import normalize_key
from .leases import Leases
from .sanitize import sanitize_text
from .scope import FINISHED
from .statedir import StateError, open_state_dir, state_dir_path
from .store import Store

RETAIN_AFTER = timedelta(hours=24)
SHOW_EVENTS = 20
_SITE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}")
_LABEL_RE = re.compile(r"[^=\s][^=]*=.+", re.DOTALL)
_SHA_RE = re.compile(r"[0-9a-f]{7,64}")
_BRANCH_RE = re.compile(r"[A-Za-z0-9._/@+-]{1,255}")
_TS_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
_PENDING_ID_RE = re.compile(r"pd-[a-z2-7]{8}")
_SNAKE_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")


def _text(value: Any, pattern: re.Pattern[str]) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _opt(check: Callable[[Any], bool]) -> Callable[[Any], bool]:
    return lambda value: value is None or check(value)


def _bounded(value: Any, low: int, high: int) -> bool:
    return isinstance(value, str) and low <= len(value) <= high


def _change(value: Any) -> dict[str, Any] | None:
    """One schema ``change`` (a closed object), or None when it does not fit."""
    if not isinstance(value, dict) or not all(k in value for k in ("step", "field", "from", "to")):
        return None
    if not _bounded(value["step"], 1, 32) or not _bounded(value["field"], 1, 64):
        return None
    for end in ("from", "to"):
        v = value[end]
        is_int = isinstance(v, int) and not isinstance(v, bool)
        if not (v is None or _bounded(v, 0, 64) or is_int):
            return None
    return {k: value[k] for k in ("step", "field", "from", "to")}


def _changes(value: Any) -> list[dict[str, Any]] | None:
    if not isinstance(value, list):
        return None
    return [c for c in map(_change, value) if c is not None][:64]


def _previous(value: Any) -> bool:
    return value is None or (
        isinstance(value, dict)
        and set(value) == {"status", "sprint_ids"}
        and (value["status"] is None or _bounded(value["status"], 1, 64))
        and isinstance(value["sprint_ids"], list)
        and len(value["sprint_ids"]) <= 64
        and all(_int(i) for i in value["sprint_ids"])
    )


def _intent(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and set(value) == {"assign", "sprint_id"}
        and isinstance(value["assign"], bool)
        and (value["sprint_id"] is None or _int(value["sprint_id"]))
    )


def _is_ts(value: Any) -> bool:
    return _text(value, _TS_RE)


# The keys of the closed objects in schemas/defs.json (link_facts, pending_details), each with a
# check that its stored value fits the schema for that key.
_FACT_CHECKS: dict[str, Callable[[Any], bool]] = {
    "state": lambda v: v in ("open", "closed", "merged"),
    "draft": lambda v: isinstance(v, bool),
    "head_sha": _opt(lambda v: _text(v, _SHA_RE)),
    "head_ref": _opt(lambda v: _text(v, _BRANCH_RE)),
    "base_ref": _opt(lambda v: _text(v, _BRANCH_RE)),
    "is_fork": lambda v: isinstance(v, bool),
    "merged_head_sha": _opt(lambda v: _text(v, _SHA_RE)),
    "updated_at": _opt(_is_ts),
    "activity_at": _opt(_is_ts),
}
_DETAIL_CHECKS: dict[str, Callable[[Any], bool]] = {
    "plans": lambda v: isinstance(v, dict),
    "overrides": lambda v: isinstance(v, dict),
    "unattended": lambda v: isinstance(v, bool),
    "restart": lambda v: isinstance(v, bool),
    "previous": _previous,
    "intent": _intent,
    "superseded_by": lambda v: _text(v, _PENDING_ID_RE),
    "superseded_by_event": lambda v: _text(v, _SNAKE_RE),
    "rejected_by": lambda v: _text(v, _SNAKE_RE),
    "reason": lambda v: _text(v, _SNAKE_RE),
    "hint": lambda v: _bounded(v, 0, 256),
    "apply_error": lambda v: isinstance(v, dict),
    "job_id": lambda v: _bounded(v, 1, 128),
    "attempt": _int,
}
TITLE_MAX = 1024  # maxLength of a title in schemas/defs.json
_PR_URL = re.compile(
    r"https?://([^/\s]+)/(.+?)/(?:-/)?(?:pull|merge_requests)/([0-9]+)(?:[/?#].*)?", re.IGNORECASE
)


@dataclass
class Output:
    """What a command prints, left to the CLI (the one place that prints): the ``--json`` value
    (``None`` when the command has none), the lines for stdout and the lines for stderr. With
    ``--json`` and a value, the value is printed instead of ``stdout``; without a value ``stdout``
    is printed in both modes (``export``)."""

    data: Any = None
    stdout: Iterable[str] = ()
    stderr: list[str] = field(default_factory=list)


class CommandError(Exception):
    """A command failure: the exit code and the error envelope fields."""

    def __init__(
        self,
        exit_code: int,
        code: str,
        message: str,
        *,
        reason: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.code = code
        self.reason = reason
        self.details = details or {}


def usage(message: str, reason: str | None = None) -> CommandError:
    return CommandError(2, "invalid_argument", message, reason=reason)


def not_found(what: str) -> CommandError:
    return CommandError(10, "not_found", f"no such {what}")


# --- the Lookup rule, store half ------------------------------------------------------------------


def _json(text: str | None, kind: type, what: str) -> Any:
    """A stored JSON value of the expected type; ``None`` for SQL NULL."""
    if text is None:
        return None
    try:
        value = json.loads(text)
    except ValueError as exc:
        raise StateError("state_corrupt", f"a stored {what} is not valid") from exc
    if not isinstance(value, kind):
        raise StateError("state_corrupt", f"a stored {what} is not valid")
    return value


def parse_typed_key(typed: str) -> tuple[str | None, str]:
    """The site (or ``None``) and the canonical key of a typed ``KEY`` or ``site:KEY``; exit 2
    when it is neither."""
    site: str | None = None
    raw = typed
    if ":" in typed:
        site, _, raw = typed.partition(":")
        if _SITE_RE.fullmatch(site) is None:
            raise usage("the site of KEY is not a valid site name")
    key = normalize_key(raw)
    if key is None:
        raise usage("KEY is not a ticket key (for example PROJ-123 or site:PROJ-123)")
    return site, key


def find_work_ids(conn: sqlite3.Connection, typed: str) -> list[str]:
    """The work ids a typed ``KEY`` or ``site:KEY`` names, sorted (docs/interface.md, Lookup: a
    bare key is matched against ``key`` and ``requested_keys`` of every site, ``site:KEY`` within
    that site). A typed key is matched in any ASCII case. A value that is not a key exits 2."""
    site, key = parse_typed_key(typed)
    found: list[str] = []
    for work_id, row_site, row_key, requested in conn.execute(
        "SELECT id, site, key, requested_keys FROM work_items ORDER BY id"
    ):
        if site is not None and row_site != site:
            continue
        keys = _json(requested, list, "requested_keys")
        if work_id == f"{row_site}:{key}" or row_key == key or key in keys:
            found.append(work_id)
    return found


def resolve_one(conn: sqlite3.Connection, typed: str) -> str:
    """The one work id ``typed`` names: exit 10 for none, 21 for several."""
    found = find_work_ids(conn, typed)
    if not found:
        raise not_found("work item")
    if len(found) > 1:
        raise CommandError(
            21,
            "ambiguous_key",
            "the key matches several work items; name the site (site:KEY)",
            details={"candidates": found},
        )
    return found[0]


# --- stored rows to objects -----------------------------------------------------------------------

_ITEM_COLUMNS = (
    "id, site, key, requested_keys, board, title, phase, repo, branch, base, claim, previous, "
    "started_status, steps, job, agent, cleanup_teardown, cleanup_claim, restore_state, "
    "last_report, last_artifact, rejected_claims, merge_wait, store_id, created, updated"
)


def _rows(conn: sqlite3.Connection, sql: str, *args: object) -> list[sqlite3.Row]:
    cursor = conn.execute(sql, args)
    cursor.row_factory = sqlite3.Row
    return cursor.fetchall()


def _keep_facts(value: dict[str, Any] | None) -> dict[str, Any] | None:
    """The link facts when every key of the closed schema is stored with a fitting value; the
    schema allows no partial object, so anything else reads as ``None`` (no facts)."""
    if value is None or not all(
        name in value and check(value[name]) for name, check in _FACT_CHECKS.items()
    ):
        return None
    return {name: value[name] for name in _FACT_CHECKS}


def _keep_details(value: dict[str, Any] | None) -> dict[str, Any]:
    """The stored details keys that fit the closed schema (an unknown key or a value of the wrong
    shape is not printed)."""
    kept: dict[str, Any] = {}
    if value is None:
        return kept
    if "changes" in value and (changes := _changes(value["changes"])) is not None:
        kept["changes"] = changes
    for name, check in _DETAIL_CHECKS.items():
        if name in value and check(value[name]):
            kept[name] = value[name]
    return kept


def _pick(value: Any, names: tuple[str, ...]) -> dict[str, Any] | None:
    return None if value is None else {name: value.get(name) for name in names}


def _job(row: sqlite3.Row) -> dict[str, Any] | None:
    job = _json(row["job"], dict, "job")
    if job is None:
        return None
    return {
        "id": job.get("id"),
        "status": job.get("status") or "unknown",
        "foreground": bool(job.get("foreground", False)),
    }


def _agent(row: sqlite3.Row) -> dict[str, Any] | None:
    agent = _json(row["agent"], dict, "agent")
    return _pick(agent, ("id", "status", "needs_attention"))


def _labels(row: sqlite3.Row) -> list[str]:
    work_id: str = row["id"]
    key = work_id[len(row["site"]) + 1 :] if work_id.startswith(f"{row['site']}:") else row["key"]
    labels = [f"ticket={key}", "owner=ticket-work"]
    # ``start`` always sets board and repo; the schema (work_labels, minItems 4, and the required
    # repo/board strings) has no form for a NULL, so a row without them is not schema-valid.
    labels += [f"{name}={row[name]}" for name in ("repo", "board") if row[name] is not None]
    return labels


def _details(row: sqlite3.Row) -> dict[str, Any]:
    return _keep_details(_json(row["details"], dict, "pending details"))


def pending_record(row: sqlite3.Row, now_ts: str) -> dict[str, Any]:
    """One stored pending row as the schema's pending record. An open record past its expiry
    reads as ``expired``; a record with no stored expiry (which a writer never leaves) reads its
    ``created`` time as the expiry. A resolved record keeps its stored status."""
    expires = row["expires"] or row["created"]
    status = row["status"]
    if status == "open" and expires < now_ts:
        status = "expired"
    return {
        "id": row["id"],
        "tool": "ticket-work",
        "action": row["action"],
        "target": row["work_id"],
        "created": row["created"],
        "summary": (row["summary"] or "")[:TITLE_MAX],
        "expires": expires,
        "actor": row["actor"],
        "plan_sha256": _json(row["plan_sha256"], dict, "plan_sha256") or {},
        "launch_sha256": row["launch_sha256"],
        "rule": row["rule"],
        "event": row["event"],
        "escalated_by": row["escalated_by"],
        "status": status,
        "details": _details(row),
    }


def _pending_records(conn: sqlite3.Connection, work_id: str, now_ts: str) -> list[dict[str, Any]]:
    """The unresolved pending records of an item (a record past its expiry reads as expired)."""
    return [
        pending_record(row, now_ts)
        for row in _rows(
            conn,
            "SELECT * FROM pending WHERE work_id = ? AND status = 'open' ORDER BY created, id",
            work_id,
        )
    ]


def _links(conn: sqlite3.Connection, work_id: str) -> list[dict[str, Any]]:
    links: list[dict[str, Any]] = []
    for row in _rows(
        conn, "SELECT * FROM links WHERE work_id = ? ORDER BY created, pr_id", work_id
    ):
        links.append(
            {
                "pr_id": row["pr_id"],
                "repo_id": row["repo_id"],
                "pr": row["url"] or row["pr_id"],
                "repo": row["repo_display"] or row["repo_id"],
                "tier": row["tier"],
                "state": row["state"],
                "counts": bool(row["counts"]),
                "label_synced": bool(row["label_synced"]),
                "facts": _keep_facts(_json(row["facts"], dict, "link facts")),
                "linked_at": row["created"],
            }
        )
    return links


def link_objects(conn: sqlite3.Connection, work_id: str) -> list[dict[str, Any]]:
    """The ``link`` objects of a work item (every state), as ``show`` prints them."""
    return _links(conn, work_id)


def _events(conn: sqlite3.Connection, work_id: str) -> list[dict[str, Any]]:
    return [
        {
            "event": row["event"],
            "event_key": row["event_key"],
            "outcome": row["outcome"],
            "reason": row["reason"],
            "ts": row["ts"],
            "rule": row["rule"],
            "pending_id": row["pending_id"],
        }
        for row in _rows(
            conn,
            # a reserved row (no outcome yet: a stop between its phase change and its rule) is
            # not an outcome and not a pending record: it is not shown
            "SELECT * FROM events WHERE work_id = ? AND outcome IS NOT NULL "
            "ORDER BY ts DESC, rowid DESC LIMIT ?",
            work_id,
            SHOW_EVENTS,
        )
    ]


def _attention(conn: sqlite3.Connection, work_id: str) -> list[dict[str, Any]]:
    return [
        {"reason": e["reason"], "detail": e["detail"], "since": e["since"]}
        for e in attention_store.read(conn, work_id)
    ]


def _artifact(row: sqlite3.Row) -> dict[str, Any] | None:
    artifact = _json(row["last_artifact"], dict, "last_artifact")
    if artifact is None:
        return None
    prs = artifact.get("prs")
    return {
        "prs": [_pick(p, ("url", "pr_id", "verdict")) for p in prs if isinstance(p, dict)]
        if isinstance(prs, list)
        else [],
        "branch": artifact.get("branch"),
        "summary_sha256": artifact.get("summary_sha256"),
    }


def _rejected(row: sqlite3.Row) -> list[dict[str, Any]]:
    stored = _json(row["rejected_claims"], list, "rejected_claims")
    return [_pick(c, ("url", "why")) or {} for c in stored if isinstance(c, dict)]


def work_item(
    store: Store, conn: sqlite3.Connection, row: sqlite3.Row, now_ts: str
) -> dict[str, Any]:
    """The ``show`` object of one stored work item."""
    work_id: str = row["id"]
    attention = _attention(conn, work_id)
    pending = _pending_records(conn, work_id, now_ts)
    holder = f"ticket-work:{store.instance}:{row['store_id']}" if row["store_id"] else store.holder
    steps = _json(row["steps"], list, "steps")
    return {
        "id": work_id,
        "site": row["site"],
        "key": row["key"],
        "requested_keys": _json(row["requested_keys"], list, "requested_keys"),
        "board": row["board"],
        "title": (row["title"] or "")[:TITLE_MAX],
        "phase": row["phase"],
        "needs_attention": bool(attention),
        "attention": attention,
        "repo": row["repo"],
        "branch": row["branch"],
        "base": row["base"],
        "holder": holder,
        "claim": _pick(_json(row["claim"], dict, "claim"), ("expires_at", "renewed_at", "state")),
        "previous": _pick(_json(row["previous"], dict, "previous"), ("status", "sprint_ids")),
        "started_status": row["started_status"],
        "steps": [_pick(s, ("step", "status")) for s in steps if isinstance(s, dict)],
        "job": _job(row),
        "agent": _agent(row),
        "links": _links(conn, work_id),
        "pending": [p["id"] for p in pending],
        "cleanup": {"teardown": row["cleanup_teardown"], "claim": row["cleanup_claim"]},
        "restore_state": row["restore_state"],
        "last_report": _pick(_json(row["last_report"], dict, "last_report"), ("status", "summary")),
        "last_artifact": _artifact(row),
        "rejected_claims": _rejected(row),
        "merge_wait": row["merge_wait"],
        "labels": _labels(row),
        "created": row["created"],
        "updated": row["updated"],
        "pending_records": pending,
        "events": _events(conn, work_id),
    }


def _lease_age(store: Store, work_id: str) -> int | None:
    """Seconds since the live holder of the item's ticket lease took it, else ``None`` (a lease row
    of a dead holder is not held)."""
    info = Leases(store).info("ticket", work_id)
    if info is None or not info.alive:
        return None
    return max(0, int(info.age_s))


def _pr_brief(link: dict[str, Any]) -> dict[str, Any]:
    facts = link["facts"] or {}
    return {
        "pr": link["pr"],
        "pr_state": facts.get("state"),
        "draft": facts.get("draft"),
        "link_state": link["state"],
        "counts": link["counts"],
    }


def work_summary(
    store: Store, conn: sqlite3.Connection, row: sqlite3.Row, now_ts: str
) -> dict[str, Any]:
    """The ``list`` row of one stored work item."""
    work_id: str = row["id"]
    pending = _pending_records(conn, work_id, now_ts)
    attention = _attention(conn, work_id)
    return {
        "id": work_id,
        "site": row["site"],
        "key": row["key"],
        "board": row["board"],
        "title": (row["title"] or "")[:TITLE_MAX],
        "phase": row["phase"],
        "needs_attention": bool(attention),
        "repo": row["repo"],
        "branch": row["branch"],
        "job": _job(row),
        "agent": _agent(row),
        "pending": [p["id"] for p in pending],
        "merge_wait": row["merge_wait"],
        "labels": _labels(row),
        "created": row["created"],
        "updated": row["updated"],
        "attention": [a["reason"] for a in attention],
        "prs": [_pr_brief(link) for link in _links(conn, work_id)],
    }


# --- list -----------------------------------------------------------------------------------------


def _normalize_pr(text: str) -> str:
    """``host/path#N`` for a pull request URL, else the text itself (case-insensitive host)."""
    match = _PR_URL.fullmatch(text)
    if match is None:
        return text
    return f"{match.group(1).lower()}/{match.group(2)}#{match.group(3)}"


def _link_matches(link: dict[str, Any], wanted: str) -> bool:
    if link["state"] == "ignored":
        return False
    names = {link["pr_id"], link["pr"], _normalize_pr(str(link["pr"]))}
    return wanted in names or _normalize_pr(wanted) in names


def _hidden_by_age(row: sqlite3.Row, attention: list[dict[str, Any]], cutoff: str) -> bool:
    """Finished more than 24 hours ago, no attention and no outstanding cleanup."""
    updated = row["updated"]
    return (
        row["phase"] in FINISHED
        and durations.is_ts(updated)
        and updated < cutoff
        and not attention
        and row["cleanup_teardown"] not in ("pending", "refused")
    )


def list_items(args: argparse.Namespace) -> Output:
    for label in args.label or []:
        if _LABEL_RE.fullmatch(label) is None:
            raise usage(f"--label {label!r} is not k=v")
    try:
        parsed = listquery.resolve(args)  # before the store is opened: a bad query prints nothing
        context = args.context
        store = context.open_store_if_exists()
        items: list[dict[str, Any]] = []
        if store is not None:
            with store:
                items = _list(store, args, parsed)
    except query.QueryError as exc:
        details = {} if exc.position is None else {"position": exc.position}
        raise CommandError(
            2, "invalid_argument", str(exc), reason=exc.reason, details=details
        ) from exc
    return Output({"items": items, "count": len(items)}, [] if args.json else render_list(items))


def _list(
    store: Store,
    args: argparse.Namespace,
    parsed: query.Query | None,
    at: datetime | None = None,
) -> list[dict[str, Any]]:
    """The rows ``list`` shows: the age rule and the flags, then the query (ANDed with them: a
    query only narrows, and only ``--all`` lifts the age rule), in the query's order."""
    conn = store.conn
    moment = at or durations.now()
    now_ts = durations.format_ts(moment)
    cutoff = durations.format_ts(moment - RETAIN_AFTER)
    phases = set(args.phase or [])
    items: list[dict[str, Any]] = []
    sql = f"SELECT {_ITEM_COLUMNS} FROM work_items ORDER BY updated DESC, id"
    for row in _rows(conn, sql):
        if args.board is not None and row["board"] != args.board:
            continue
        if phases and row["phase"] not in phases:
            continue
        attention = _attention(conn, row["id"])
        if args.needs_attention and not attention:
            continue
        if not args.needs_attention and not args.all and _hidden_by_age(row, attention, cutoff):
            continue
        summary = work_summary(store, conn, row, now_ts)
        if any(label not in summary["labels"] for label in args.label or []):
            continue
        if args.pr is not None and not any(
            _link_matches(link, args.pr) for link in _links(conn, row["id"])
        ):
            continue
        if parsed is not None and not query.matches(parsed, summary, moment):
            continue
        items.append(summary)
    return query.sort_rows(items, parsed or query.Query(None), moment)


def list_summaries(
    store: Store,
    parsed: query.Query | None = None,
    *,
    all_items: bool = False,
    moment: datetime | None = None,
) -> list[dict[str, Any]]:
    """The rows of ``list`` (no other flag) for a caller that holds the store, such as ``browse``:
    the same function, so the screen can never show a row ``list`` would not."""
    flags = argparse.Namespace(
        board=None, phase=None, needs_attention=False, label=None, pr=None, all=all_items
    )
    return _list(store, flags, parsed, moment)


def count_hidden_by_age(store: Store, moment: datetime | None = None) -> int:
    """How many items the age rule of ``list`` hides (finished more than 24 hours ago, no
    attention, no outstanding cleanup), counted without building their summaries."""
    conn = store.conn
    cutoff = durations.format_ts((moment or durations.now()) - RETAIN_AFTER)
    return sum(
        1
        for row in _rows(conn, f"SELECT {_ITEM_COLUMNS} FROM work_items")
        # only a finished item can be aged out: the attention query runs for those alone
        if row["phase"] in FINISHED and _hidden_by_age(row, _attention(conn, row["id"]), cutoff)
    )


def _line(value: object) -> str:
    return sanitize_text("" if value is None else str(value))


def render_list(items: list[dict[str, Any]]) -> list[str]:
    if not items:
        return ["no work items"]
    columns = [
        (
            _line(item["id"]),
            _line(item["phase"]),
            _line(",".join(item["attention"]) or "-"),
            _line(item["updated"]),
            _line(item["title"]),
        )
        for item in items
    ]
    widths = [max(len(c[i]) for c in columns) for i in range(4)]
    return ["  ".join(c[i].ljust(widths[i]) for i in range(4)) + "  " + c[4] for c in columns]


# --- show -----------------------------------------------------------------------------------------


def show_item(args: argparse.Namespace) -> Output:
    store = args.context.open_store_if_exists()
    if store is None:
        parse_typed_key(args.key)  # a value that is not a key is exit 2, not exit 10
        raise not_found("work item")
    with store:
        conn = store.conn
        work_id = resolve_one(conn, args.key)
        item = work_detail(store, work_id)
    if item is None:  # deleted between the lookup and the read
        raise not_found("work item")
    return Output(item, [] if args.json else render_show(item))


def work_detail(store: Store, work_id: str) -> dict[str, Any] | None:
    """The ``show`` object of the work item with this exact id (with its lease age), or ``None``
    when there is none; the one function ``show`` and ``browse`` read the detail with."""
    conn = store.conn
    rows = _rows(conn, f"SELECT {_ITEM_COLUMNS} FROM work_items WHERE id = ?", work_id)
    if not rows:
        return None
    item = work_item(store, conn, rows[0], durations.format_ts(durations.now()))
    item["lease_age_s"] = _lease_age(store, work_id)
    return item


def _detail(detail: object) -> str:
    return "" if detail is None else " " + _line(json.dumps(detail, sort_keys=True))


def render_show(item: dict[str, Any]) -> list[str]:
    out = [f"{_line(item['id'])}  {_line(item['phase'])}", f"title: {_line(item['title'])}"]
    out.append(
        f"board: {_line(item['board'])}  repo: {_line(item['repo'])}  "
        f"branch: {_line(item['branch'])}  base: {_line(item['base'])}"
    )
    if item["requested_keys"]:
        out.append("requested keys: " + _line(", ".join(item["requested_keys"])))
    out.append(f"created: {_line(item['created'])}  updated: {_line(item['updated'])}")
    if item["attention"]:
        out.append("attention:")
        for entry in item["attention"]:
            head = f"  {_line(entry['reason'])} since {_line(entry['since'])}"
            out.append(head + _detail(entry["detail"]))
    else:
        out.append("attention: none")
    job = item["job"]
    if job is None:
        out.append("job: none")
    else:
        kind = "foreground" if job["foreground"] else _line(job["id"])
        out.append(f"job: {kind} {_line(job['status'])}")
    agent = item["agent"]
    if agent is None:
        out.append("agent: none")
    else:
        out.append(
            f"agent: {_line(agent['id'])} {_line(agent['status'])} "
            f"attention={_line(agent['needs_attention'] or '-')}"
        )
    claim = item["claim"]
    if claim is not None:
        out.append(
            f"claim: {_line(claim['state'])} renewed {_line(claim['renewed_at'])} "
            f"expires {_line(claim['expires_at'])}"
        )
    out.append(
        f"cleanup: teardown={_line(item['cleanup']['teardown'])} "
        f"claim={_line(item['cleanup']['claim'])}"
    )
    if item["merge_wait"]:
        out.append(f"merge wait: {_line(item['merge_wait'])}")
    if item["lease_age_s"] is not None:
        out.append(f"ticket lease held for {item['lease_age_s']}s")
    report = item["last_report"]
    if report is not None:
        out.append(f"last report: {_line(report['status'])}")
        for text in sanitize_text(str(report["summary"] or ""), body=True).split("\n"):
            out.append(f"  {text}")
    out.append("links:" if item["links"] else "links: none")
    for link in item["links"]:
        facts = link["facts"] or {}
        out.append(
            f"  {_line(link['pr'])} {_line(link['state'])} tier={_line(link['tier'])} "
            f"pr={_line(facts.get('state') or '-')} counts={str(link['counts']).lower()}"
        )
    out.append("pending:" if item["pending_records"] else "pending: none")
    for record in item["pending_records"]:
        out.append(
            f"  {_line(record['id'])} {_line(record['action'])} {_line(record['status'])} "
            f"expires {_line(record['expires'])}: {_line(record['summary'])}"
        )
    out.append("events:" if item["events"] else "events: none")
    for event in item["events"]:
        reason = f" ({_line(event['reason'])})" if event["reason"] else ""
        out.append(
            f"  {_line(event['ts'])} {_line(event['event'])} {_line(event['event_key'])} "
            f"{_line(event['outcome'])}{reason}"
        )
    return out


# --- export ---------------------------------------------------------------------------------------


def _open_audit() -> int | None:
    """A read-only descriptor of ``audit.jsonl``, or ``None`` when there is none. The directory
    and the file are checked like the writer checks them; nothing is created."""
    directory = state_dir_path()
    try:
        os.lstat(directory)
    except (FileNotFoundError, NotADirectoryError):
        return None
    dir_fd = open_state_dir(directory, create=False)
    try:
        try:
            fd = os.open(AUDIT_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise StateError("unsafe_state_dir", f"{AUDIT_FILE} cannot be opened safely") from exc
    finally:
        os.close(dir_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise StateError("unsafe_state_dir", f"{AUDIT_FILE} is not a regular file of this user")
        if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise StateError("unsafe_state_dir", f"{AUDIT_FILE} is writable by group or others")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _audit_lines(fd: int) -> Iterator[bytes]:
    """The complete lines of the file, each at most ``MAX_RECORD_BYTES`` long counting its newline
    (the writer's cap); a longer line is skipped to its end (bounded memory)."""
    with os.fdopen(fd, "rb") as handle:
        while piece := handle.readline(MAX_RECORD_BYTES + 1):
            if len(piece) > MAX_RECORD_BYTES:
                while not piece.endswith(b"\n"):
                    piece = handle.readline(MAX_RECORD_BYTES + 1)
                    if not piece:
                        break
                continue
            yield piece


def _reject_constant(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")


def _finite(text: str) -> float:
    value = float(text)
    if value != value or value in (float("inf"), float("-inf")):
        raise ValueError("a number out of range")
    return value


def _records(fd: int, *, since: str | None, after_seq: int | None) -> Iterator[dict[str, Any]]:
    """Filter the records of the open audit file ``fd`` (which this generator closes)."""
    for line in _audit_lines(fd):
        try:
            record = json.loads(line, parse_constant=_reject_constant, parse_float=_finite)
        except (ValueError, RecursionError):
            continue
        if not isinstance(record, dict):
            continue
        seq, ts = record.get("seq"), record.get("ts")
        if not isinstance(seq, int) or isinstance(seq, bool) or not isinstance(ts, str):
            continue
        if not durations.is_ts(ts):
            continue
        if after_seq is not None and seq <= after_seq:
            continue
        if since is not None and ts < since:
            continue
        yield record


def _encode_record(record: dict[str, Any]) -> str:
    return json.dumps(record, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


@dataclass
class _Target:
    """A new ``--to`` file and the verified parent directory it was created in."""

    handle: TextIO
    dir_fd: int
    name: str
    ident: tuple[int, int]

    def discard(self) -> None:
        """Remove the file this export created (by name inside the verified parent directory, and
        only when that name still is the same file); never raises."""
        try:
            self.handle.close()
        except OSError:
            pass
        try:
            now = os.stat(self.name, dir_fd=self.dir_fd, follow_symlinks=False)
            if (now.st_dev, now.st_ino) == self.ident:
                os.unlink(self.name, dir_fd=self.dir_fd)
        except OSError:
            pass


def _open_target(path: str) -> _Target:
    """A new file for ``--to`` (mode 0600, never an existing file or a symbolic link)."""
    directory, name = os.path.split(path)
    if not name:
        raise usage("--to must name a file")
    try:
        dir_fd = os.open(directory or ".", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError as exc:
        raise usage(f"--to cannot be written: {type(exc).__name__}") from exc
    try:
        fd = os.open(
            name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=dir_fd,
        )
    except FileExistsError as exc:
        os.close(dir_fd)
        raise usage("--to names a file that exists; export writes a new file") from exc
    except OSError as exc:
        os.close(dir_fd)
        raise usage(f"--to cannot be written: {type(exc).__name__}") from exc
    info = os.fstat(fd)
    handle = os.fdopen(fd, "w", encoding="ascii", newline="\n")
    return _Target(handle, dir_fd, name, (info.st_dev, info.st_ino))


def export_audit(args: argparse.Namespace) -> Output:
    if args.after_seq is not None and args.after_seq < 0:
        raise usage("--after-seq must be at least 0")
    since: str | None = None
    if args.since is not None:
        moment = durations.parse_since(args.since, at=durations.now())
        if moment is None:
            raise usage(
                "--since is not a time: use an RFC 3339 timestamp, a date YYYY-MM-DD or a "
                "duration such as 12h or 7d"
            )
        since = durations.format_ts(moment)
    # The audit file is opened and checked before any target file is created.
    fd = _open_audit()
    records = iter(()) if fd is None else _records(fd, since=since, after_seq=args.after_seq)
    lines = (_encode_record(r) for r in records)
    if args.to is None:
        return Output(None, lines)
    try:
        target = _open_target(args.to)
    except BaseException:
        if fd is not None:
            os.close(fd)
        raise
    try:
        for line in lines:
            target.handle.write(line + "\n")
        target.handle.close()
    except BaseException:
        target.discard()
        raise
    finally:
        close = getattr(records, "close", None)
        if close is not None:
            close()
        os.close(target.dir_fd)
    return Output()
