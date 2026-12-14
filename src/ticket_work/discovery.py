"""The Discovery and Read steps of ``sync`` (docs/interface.md, Discovery and read).

Discovery lists the user's pull requests per mapped repository (``forgectl prs``) with a cursor per
repository; Read refreshes the stored facts of the linked pull requests (``forgectl show``, and
``snapshot --no-bodies`` for the idle signal) and checks the hosts of the agent's artifact claims.
Linking by tier is ``linking`` (#35) and the stale flags are ``stale`` (#38): this module stores
facts and nothing else about a link, and hands the listing to later steps through
``DiscoveryState``.

Rules the code keeps:

* Only read commands of forgectl are called. Everything it prints is untrusted (``prlist``).
* An empty list is never evidence that a pull request is absent: only a ``show`` exit 10 marks a
  link ``missing`` (and the rename lookup can restore it).
* A cursor advances only for a repository whose listing is ``complete``, only in a full ``sync``
  (``sync KEY`` reads the cursors and stores none), and never backwards.
* One failing repository, link or item never stops the others; every failure is reported through
  the ``report`` callback so the item gets ``sync_failed``.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final
from urllib.parse import urlsplit

from . import durations
from .gateway import Gateway, LowerFailure
from .prlist import (
    PR_REF_RE,
    BadOutput,
    Listing,
    PrItem,
    facts_of,
    newest_activity,
    norm_ts,
    parse_listing,
    parse_show,
    parse_ts,
)

CURSOR_META: Final = "discovery_cursor:"
LIST_LIMIT: Final = "1000"
HOST_WIDE_MIN: Final = 6  # "more than 5 repositories on one host"
SPLIT_STATES: Final = ("open", "closed", "merged")
DEFAULT_OVERLAP: Final = timedelta(hours=1)
DEFAULT_REREAD: Final = timedelta(hours=1)
DEFAULT_IDLE: Final = timedelta(days=14)
MAX_REJECTED: Final = 20
CLEANUP_OUTSTANDING: Final = ("pending", "refused")

# report(work_id, code, message, mark=..., tool=..., lower_error=...)
Report = Callable[..., None]


def host_of(repo: str) -> str:
    """The host part of a ``host/path`` repository id (lower case)."""
    return repo.split("/", 1)[0].lower()


def idle_after(config: Mapping[str, Any]) -> timedelta:
    """``sync.pr_idle_after`` (default 14 days): the idle threshold of the probe and of the flag."""
    return _duration(config, "pr_idle_after", DEFAULT_IDLE)


def early_min_interval(config: Mapping[str, Any]) -> timedelta:
    """``sync.early_min_interval`` (default 60 seconds): the throttle of ``sync --early``."""
    return _duration(config, "early_min_interval", timedelta(seconds=60))


def _duration(config: Mapping[str, Any], key: str, default: timedelta) -> timedelta:
    sync = config.get("sync")
    raw = sync.get(key) if isinstance(sync, dict) else None  # pyright: ignore[reportUnknownMemberType]
    found = durations.parse_duration(raw) if isinstance(raw, str) else None
    return default if found is None else found


@dataclass
class DiscoveryState:
    """What Discovery learned in one pass, for Read and the steps of #35 and #38.

    ``items`` maps a ``pr_id`` to its list item (only items of mapped repositories), ``failed``
    holds the repositories whose listing failed or stayed incomplete, ``hostwide`` caches the
    host-wide rename lookups of Read (``None``: the lookup failed)."""

    items: dict[str, PrItem] = field(default_factory=lambda: {})
    complete: set[str] = field(default_factory=lambda: set())
    failed: set[str] = field(default_factory=lambda: set())
    hostwide: dict[str, tuple[PrItem, ...] | None] = field(default_factory=lambda: {})


class Forge:
    """The read commands of forgectl behind the gateway (``check=False``: the exit is judged
    here)."""

    def __init__(self, gateway: Gateway) -> None:
        self.gateway = gateway

    def prs(self, args: Sequence[str]) -> Listing:
        result = self.gateway.call("forgectl", ["--json", "prs", *args], check=False)
        if result.exit_code not in (0, 12) or (result.exit_code == 12 and not _is_listing(result)):
            raise result.failure()
        listing = parse_listing(result.data)
        if result.exit_code == 12:  # partial_results: a host failed, whatever else it printed
            return Listing(listing.items, False)
        return listing

    def show(self, ref: str) -> PrItem | None:
        """``None`` for exit 10 (the pull request is not there under that name)."""
        if PR_REF_RE.fullmatch(ref) is None:
            raise BadOutput("the stored pull request reference is not usable")
        result = self.gateway.call("forgectl", ["--json", "show", ref], check=False)
        if result.exit_code == 10:
            return None
        if result.exit_code != 0:
            raise result.failure()
        return parse_show(result.data)

    def snapshot(self, ref: str) -> datetime | None:
        if PR_REF_RE.fullmatch(ref) is None:
            raise BadOutput("the stored pull request reference is not usable")
        result = self.gateway.call(
            "forgectl", ["--json", "snapshot", ref, "--no-bodies"], check=False
        )
        if result.exit_code != 0:
            raise result.failure()
        return newest_activity(result.data)


def _is_listing(result: Any) -> bool:
    data = result.data
    return isinstance(data, dict) and isinstance(data.get("items"), list)  # pyright: ignore[reportUnknownMemberType]


def _failure(report: Report, work_id: str | None, exc: Exception, where: str) -> None:
    if isinstance(exc, LowerFailure):
        report(
            work_id,
            exc.code,
            exc.message,
            mark=exc.lower_code or exc.reason or exc.code,
            tool=exc.tool,
            lower_error=exc.lower_error,
        )
    else:
        report(
            work_id,
            "lower_failed",
            f"forgectl printed an answer that cannot be used ({where})",
            mark="bad_output",
            tool="forgectl",
        )


# --- cursors ---------------------------------------------------------------------------------


def load_cursors(conn: sqlite3.Connection) -> dict[str, str]:
    """The stored cursors, none later than the run clock (a poisoned store is healed on load)."""
    clock = durations.format_ts(durations.now())
    cursors: dict[str, str] = {}
    for key, value in conn.execute(
        "SELECT key, value FROM meta WHERE key LIKE ?", (CURSOR_META + "%",)
    ):
        stamp = norm_ts(value)
        if stamp is not None:
            cursors[str(key)[len(CURSOR_META) :]] = min(stamp, clock)
    return cursors


def _since(start: str | None, overlap: timedelta) -> str | None:
    moment = parse_ts(start)
    if moment is None:
        return None
    return durations.format_ts(durations.back_from(moment, overlap) or moment)


# --- discovery -------------------------------------------------------------------------------


def covered_rows(rows: Sequence[sqlite3.Row]) -> list[sqlite3.Row]:
    from .scope import covers

    return [
        r
        for r in rows
        if covers(
            "discovery_read",
            str(r["phase"]),
            cleanup_outstanding=r["cleanup_teardown"] in CLEANUP_OUTSTANDING,
        )
    ]


def board_repos(config: Mapping[str, Any], board: str | None) -> list[str]:
    """The ordered, unique repositories the rules of ``board`` name."""
    boards = config.get("boards")
    entry = boards.get(board) if isinstance(boards, dict) and board is not None else None  # pyright: ignore[reportUnknownMemberType]
    rules = entry.get("repos") if isinstance(entry, dict) else None  # pyright: ignore[reportUnknownMemberType]
    seen: dict[str, None] = {}
    for rule in rules if isinstance(rules, list) else []:  # pyright: ignore[reportUnknownVariableType]
        repo = rule.get("repo") if isinstance(rule, dict) else None  # pyright: ignore[reportUnknownMemberType]
        if isinstance(repo, str):
            seen.setdefault(repo, None)
    return list(seen)


def discover(
    *,
    config: Mapping[str, Any],
    conn: sqlite3.Connection,
    forge: Forge,
    rows: Sequence[sqlite3.Row],
    report: Report,
    store_cursors: Callable[[dict[str, str]], None] | None,
) -> DiscoveryState:
    """Step 7. ``rows`` are the covered work items. ``store_cursors`` is ``None`` for a run that
    stores none (``sync KEY``)."""
    state = DiscoveryState()
    overlap = _duration(config, "overlap", DEFAULT_OVERLAP)
    boards: dict[str, list[str]] = {}
    for row in rows:
        name = row["board"]
        if isinstance(name, str) and name not in boards:
            boards[name] = board_repos(config, name)
    mapped: dict[str, None] = {}
    wide_hosts: set[str] = set()
    for repos in boards.values():
        for repo in repos:
            mapped.setdefault(repo, None)
        wide_hosts.update(
            host for host, n in Counter(host_of(r) for r in repos).items() if n >= HOST_WIDE_MIN
        )
    if not mapped:
        return state
    cursors = load_cursors(conn)
    clock = durations.format_ts(durations.now())
    starts = {repo: cursors.get(repo) or _oldest_created(rows, boards, repo) for repo in mapped}
    new_cursors: dict[str, str] = {}
    done: set[str] = set()
    for repo in mapped:
        if repo in done:
            continue
        host = host_of(repo)
        group = [r for r in mapped if host_of(r) == host] if host in wide_hosts else [repo]
        done.update(group)
        known = [starts[r] for r in group]
        # a repository with no start has to be listed from the beginning: the group then has none
        since = _since(min(s for s in known if s is not None), overlap) if all(known) else None
        base = ["--host", host] if host in wide_hosts else ["--repo", repo]
        base += ["--author", "me"]
        try:
            items, complete = _list(forge, base, since)
        except (LowerFailure, BadOutput) as exc:
            state.failed.update(group)
            _failure(_attributed(report, rows, group), None, exc, "prs")
            continue
        wanted = {r.casefold() for r in group}
        kept = [i for i in items if i.repo.casefold() in wanted]
        if items and not kept and host not in wide_hosts:
            # forgectl was asked for this repository only: an answer about others is not usable
            state.failed.update(group)
            _failure(
                _attributed(report, rows, group),
                None,
                BadOutput("prs listed no pull request of the repository asked for"),
                "prs",
            )
            continue
        for item in kept:
            state.items[item.pr_id] = item
        if not complete:
            state.failed.update(group)
            _attributed(report, rows, group)(
                None,
                "lower_failed",
                "forgectl listed pull requests incompletely",
                mark="incomplete",
            )
            continue
        state.complete.update(group)
        for repo_name in group:
            newest = max(
                (i.updated_at for i in kept if i.repo.casefold() == repo_name.casefold()),
                default=None,
            )
            if newest is not None:
                newest = min(newest, clock)  # a future update time never moves the cursor past now
                if (cursors.get(repo_name) or "") < newest:
                    new_cursors[repo_name] = newest
    if store_cursors is not None and new_cursors:
        store_cursors(new_cursors)
    return state


def _oldest_created(
    rows: Sequence[sqlite3.Row], boards: Mapping[str, list[str]], repo: str
) -> str | None:
    found = [
        stamp
        for row in rows
        if isinstance(row["board"], str)
        and repo in boards.get(row["board"], ())
        and (stamp := norm_ts(row["created"])) is not None
    ]
    return min(found) if found else None


def _list(forge: Forge, base: list[str], since: str | None) -> tuple[list[PrItem], bool]:
    """One listing; a ``complete: false`` result is re-run once split by state."""
    tail = ["--updated-since", since] if since is not None else []
    first = forge.prs([*base, "--state", "all", *tail, "--limit", LIST_LIMIT])
    if first.complete:
        return list(first.items), True
    merged: dict[str, PrItem] = {}
    complete = True
    for name in SPLIT_STATES:
        part = forge.prs([*base, "--state", name, *tail, "--limit", LIST_LIMIT])
        complete = complete and part.complete
        for item in part.items:
            merged[item.pr_id] = item
    return list(merged.values()), complete


def _attributed(report: Report, rows: Sequence[sqlite3.Row], repos: Sequence[str]) -> Report:
    """A ``report`` that names the covered items of ``repos`` (a listing failure belongs to every
    item that works in a repository it covers; with none, to the run)."""
    targets = [str(r["id"]) for r in rows if r["repo"] in repos]

    def attributed(work_id: str | None, code: str, message: str, **extra: Any) -> None:
        if work_id is None:
            if not targets:
                report(None, code, message, **extra)
            for target in targets:
                report(target, code, message, **extra)
        else:
            report(work_id, code, message, **extra)

    return attributed


# --- read ------------------------------------------------------------------------------------


def _json_dict(text: object) -> dict[str, Any] | None:
    if not isinstance(text, str):
        return None
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None  # pyright: ignore[reportUnknownVariableType]


class Reader:
    """Step 8 for one item at a time (the caller holds the ticket lease and the transaction)."""

    def __init__(
        self,
        *,
        config: Mapping[str, Any],
        conn: sqlite3.Connection,
        forge: Forge,
        state: DiscoveryState,
        report: Report,
    ) -> None:
        self.conn = conn
        self.forge = forge
        self.state = state
        self.report = report
        self.reread = _duration(config, "reread_open_after", DEFAULT_REREAD)
        self.idle = _duration(config, "pr_idle_after", DEFAULT_IDLE)
        self.overlap = _duration(config, "overlap", DEFAULT_OVERLAP)
        self.cursors = load_cursors(conn)
        # pr_id -> the facts stored before this read (None: the link had none), for each link read
        # in this run. Diagnostic only: events are derived from the stored facts and the recorded
        # events, which needs no previous facts (docs/interface.md: Rules, as implemented (1)).
        self.prev_facts: dict[str, dict[str, Any] | None] = {}

    def links(self, work_id: str) -> list[sqlite3.Row]:
        cursor = self.conn.execute(
            "SELECT * FROM links WHERE work_id = ? AND state IN ('linked', 'missing') "
            "ORDER BY created, pr_id",
            (work_id,),
        )
        cursor.row_factory = sqlite3.Row
        return cursor.fetchall()

    def due(self, link: sqlite3.Row) -> bool:
        """Whether ``show`` is needed: the list item changed, a missing link (retried), no facts,
        or an open pull request not read for ``sync.reread_open_after``."""
        facts = _json_dict(link["facts"])
        if facts is None or link["state"] == "missing":
            return True
        listed = self.state.items.get(str(link["pr_id"]))
        if listed is not None and (
            facts.get("updated_at") != listed.updated_at
            or facts.get("state") != listed.state
            or facts.get("head_sha") != listed.head_sha
            or facts.get("draft") != listed.draft
        ):
            return True
        if facts.get("state") != "open":
            return False
        read_at = parse_ts(facts.get("read_at"))
        return read_at is None or durations.now() - read_at >= self.reread

    def read_link(
        self, work_id: str, link: sqlite3.Row, write: Callable[[str, Mapping[str, Any]], None]
    ) -> None:
        """Read one link and call ``write(pr_id, columns)`` with the changed columns."""
        pr_id = str(link["pr_id"])
        ref = link["url"] if isinstance(link["url"], str) else ""
        try:
            item = self.forge.show(ref)
            changes: dict[str, Any] = {}
            if item is None:
                changes["state"] = "missing"
                found = self._renamed(link)
                if found is not None:
                    self._check_identity(link, found)
                    changes.update(url=found.pr, repo_display=found.repo, repo_id=found.repo_id)
                    item = self.forge.show(found.pr)
                    if item is None:
                        changes = {"state": "missing"}
            if item is not None:
                if item.pr_id != pr_id:
                    raise BadOutput("forgectl showed another pull request than asked")
                self._check_identity(link, item)
                changes["state"] = "linked"
                changes.update(self._refresh(work_id, link, item))
        except (LowerFailure, BadOutput) as exc:
            _failure(self.report, work_id, exc, "show")
            return
        if "facts" in changes:
            self.prev_facts[pr_id] = _json_dict(link["facts"])
        write(pr_id, changes)

    @staticmethod
    def _stored_repo(link: sqlite3.Row) -> str:
        shown = link["repo_display"]
        if isinstance(shown, str) and shown:
            return shown
        ref = link["url"] if isinstance(link["url"], str) else ""
        return ref.partition("#")[0]

    def _check_identity(self, link: sqlite3.Row, item: PrItem) -> None:
        """A ``show`` or rename answer is used only when its ``pr`` is ``<repo>#<number>`` and its
        repository is on the host the link is stored on (a rename or a move stays on its host)."""
        number = item.pr[len(item.repo) + 1 :]
        if not item.pr.startswith(item.repo + "#") or re.fullmatch(r"[0-9]+", number) is None:
            raise BadOutput("forgectl answered with a pull request reference of another repository")
        if host_of(item.repo) != host_of(self._stored_repo(link)):
            raise BadOutput("forgectl answered with a repository on another host")

    def _refresh(self, work_id: str, link: sqlite3.Row, item: PrItem) -> dict[str, Any]:
        stored = _json_dict(link["facts"]) or {}
        activity: str | None = item.updated_at
        probe_failed = False
        updated = parse_ts(item.updated_at)
        if (
            item.state == "open"
            and bool(link["counts"])
            and updated is not None
            and durations.now() - updated > self.idle
        ):
            try:
                newest = self.forge.snapshot(item.pr)
            except (LowerFailure, BadOutput) as exc:
                _failure(self.report, work_id, exc, "snapshot")
                probe_failed = True
                kept = norm_ts(stored.get("activity_at"))
                activity = max(filter(None, (kept, item.updated_at)))
            else:
                if newest is not None and newest > updated:
                    activity = durations.format_ts(newest)
        facts = facts_of(item, activity_at=activity)
        if item.state == "merged" and item.merged_at is not None:
            facts["merged_at"] = item.merged_at  # internal, for the landing rule (``linking``)
        if not probe_failed:
            facts["read_at"] = durations.format_ts(durations.now())
        elif isinstance(stored.get("read_at"), str):
            # a failed probe leaves the link due, so the next run tries the probe again
            facts["read_at"] = stored["read_at"]
        out: dict[str, Any] = {"facts": json.dumps(facts, sort_keys=True, separators=(",", ":"))}
        if item.pr != link["url"]:
            out["url"] = item.pr
        if item.repo != link["repo_display"]:
            out["repo_display"] = item.repo
        if item.repo_id != link["repo_id"]:
            out["repo_id"] = item.repo_id
        return out

    def _lookup_start(self, host: str, link: sqlite3.Row) -> str | None:
        """The oldest of the cursor-derived start and the last known ``updated_at`` of every linked
        or missing link on ``host`` (this one included): an idle pull request older than the cursor
        is still listed, also when its own ``show`` has not answered 10 yet. Computed once, before
        the first lookup of the run."""
        known = [v for r, v in self.cursors.items() if host_of(r) == host]
        starts = [min(known) if known else norm_ts(link["created"])]
        cursor = self.conn.execute(
            "SELECT facts, created, repo_display, url FROM links"
            " WHERE state IN ('linked', 'missing')"
        )
        cursor.row_factory = sqlite3.Row
        rows = cursor.fetchall()
        for other in (link, *rows):
            stored = other["repo_display"] or str(other["url"] or "").partition("#")[0]
            if host_of(str(stored)) != host:
                continue
            facts = _json_dict(other["facts"]) or {}
            starts.append(norm_ts(facts.get("updated_at")) or norm_ts(other["created"]))
        found = [s for s in starts if s is not None]
        return min(found) if found else None

    def _renamed(self, link: sqlite3.Row) -> PrItem | None:
        """One host-wide listing per host and run, matched by ``pr_id``: the pull request under
        another repository name (a rename or a move), or ``None``."""
        stored = link["repo_display"] or link["repo_id"]
        host = host_of(str(stored)) if isinstance(stored, str) else ""
        if not host:
            return None
        if host not in self.state.hostwide:
            try:
                since = _since(self._lookup_start(host, link), self.overlap)
                tail = ["--updated-since", since] if since is not None else []
                listing = self.forge.prs(
                    [
                        "--author",
                        "me",
                        "--host",
                        host,
                        "--state",
                        "all",
                        *tail,
                        "--limit",
                        LIST_LIMIT,
                    ]
                )
                self.state.hostwide[host] = listing.items
            except (LowerFailure, BadOutput) as exc:
                self.state.hostwide[host] = None
                _failure(self.report, str(link["work_id"]), exc, "prs")
        found = self.state.hostwide.get(host)
        for item in found or ():
            if item.pr_id == link["pr_id"] and item.repo != stored:
                return item
        return None


# --- artifact claims ---------------------------------------------------------------------------


def claim_hosts(config: Mapping[str, Any], board: str | None) -> set[str]:
    return {host_of(r) for r in board_repos(config, board)}


def reject_unmapped_claims(
    artifact: Mapping[str, Any], rejected: Sequence[Any], hosts: set[str]
) -> tuple[dict[str, Any], list[Any]] | None:
    """The artifact and rejected claims after the host check, or ``None`` when nothing changes.

    An ``unverified`` url whose host (the whole authority, lower case) is not the host of a
    repository the board maps becomes ``rejected`` (``why: repo_not_mapped``) without a forgectl
    call; ``linking`` shows the others and applies the ``claimed`` tier."""
    prs = artifact.get("prs")
    if not isinstance(prs, list):
        return None
    entries: list[Any] = list(prs)  # pyright: ignore[reportUnknownArgumentType, reportUnknownVariableType]
    claims: list[Any] = list(rejected)
    changed = False
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict) or entry.get("verdict") != "unverified":  # pyright: ignore[reportUnknownMemberType]
            continue
        url = entry.get("url")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if not isinstance(url, str):
            continue
        try:
            authority = urlsplit(url).netloc.lower()
        except ValueError:
            authority = ""
        if authority and authority in hosts:
            continue
        entries[index] = {**entry, "verdict": "rejected"}  # pyright: ignore[reportUnknownVariableType]
        if len(claims) < MAX_REJECTED and not any(
            isinstance(c, dict) and c.get("url") == url  # pyright: ignore[reportUnknownMemberType]
            for c in claims
        ):
            claims.append({"url": url, "why": "repo_not_mapped"})
        changed = True
    if not changed:
        return None
    return {**artifact, "prs": entries}, claims
