"""PR linking by tier (docs/interface.md, PR linking): the ``claimed``, ``branch`` and ``title``
tiers of ``sync`` and the writes the ``link`` and ``unlink`` commands share.

Everything the forge and the tickets print is untrusted: titles, branch names, authors and the
claims of an agent. The rules the code keeps:

* No tier trusts one source. A pull request is linked only after ``forgectl show`` confirmed the
  facts the tier needs (the repository of the work item, not a fork, authored by the login that
  ``forgectl whoami`` returns for the host), and the facts used are the ``show`` ones, never the
  list item's.
* ``claimed`` needs the exact recorded branch; ``branch`` needs the recorded branch exactly, or the
  whole-token key of exactly one active work item (``keys.match_work_items``); ``title`` only ever
  records a ``candidate``. A token that fits two or more active work items links to none of them
  (both get a ``candidate``). Every automatic tier needs a pull request created at or after the
  work item (an older one is a ``candidate``) and a base chain that ends at the work item's base
  (an unresolved chain is a ``candidate`` that is judged again at every run).
* A pull request linked to one work item is never linked to another automatically; one that was
  ``unlink``-ed (state ``ignored``) is never linked by discovery again.
* One failing pull request, claim or label never stops the others, and a run that repeats changes
  nothing (a link is inserted once, so ``post-link`` fires once per link).
* Argv gets only references that fit ``prlist.PR_REF_RE`` after normalization, and ``agent-spawn
  label add`` gets ``pr=<display reference>`` of the same grammar.

``counting`` and ``landed`` are the pure counting rules; ``recompute_counts`` writes the ``counts``
column. ``landed_ids`` is for the event derivation (#36).
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from . import attention, attention_store, durations, outbox, workstore
from .adoption import AGENT_ID_RE
from .audit import Attempt
from .discovery import MAX_REJECTED, DiscoveryState, Forge, board_repos, host_of
from .gateway import Gateway, LowerFailure
from .hook_payloads import WorkRef, build_payload
from .keys import match_work_items, normalize_key
from .prlist import PR_REF_RE, BadOutput, PrItem, facts_of, norm_ts
from .scope import ACTIVE
from .statedir import StateError

Report = Callable[..., None]
Transaction = Callable[[], AbstractContextManager[sqlite3.Connection]]

MAX_CLAIMS: Final = 20  # at most this many artifact claims are judged per run and item
MAX_PASSES: Final = 8  # the chain of stacked pull requests is resolved in at most this many passes
REF_URL_RE: Final = re.compile(
    r"https?://([^/\s@?#]+)/([A-Za-z0-9._/-]{1,512}?)/(?:-/)?(?:pull|merge_requests)/([0-9]{1,9})"
    r"(?:/(?:files|commits|checks|diffs|pipelines|changes))?/?(?:[?#][^\s]*)?",
    re.IGNORECASE,
)
REF_SHORT_RE: Final = re.compile(
    r"([A-Za-z0-9][A-Za-z0-9.-]{0,252}(?::[0-9]{1,5})?)/([A-Za-z0-9._/-]{1,512})#([0-9]{1,9})"
)
# the value of a ``pr=`` label as agent-spawn pins it (tests/sibling_schemas/agent-spawn/defs.json)
LABEL_VALUE_RE: Final = re.compile(r"[A-Za-z0-9._:/#@+=,-]{0,256}")
# why of a refusal or a rejected claim (``not_linkable``): the closed list of docs/interface.md
NOT_LINKABLE: Final = frozenset(
    {
        "author_not_me",
        "author_unknown",
        "repo_not_mapped",
        "linked_elsewhere",
        "not_found",
        "fork",
        "wrong_repo",
        "head_mismatch",
        "before_start",
        "base_chain",
        "bad_reference",
        "ignored",
    }
)


def normalize_ref(text: object) -> str | None:
    """``host/<full project path>#N`` of a pull request URL or reference (host in lower case,
    the number without leading zeros), or ``None``. Query, fragment and userinfo are not accepted
    in the host part; the result always fits ``prlist.PR_REF_RE``."""
    if not isinstance(text, str) or not text or len(text) > 2048:
        return None
    found = REF_URL_RE.fullmatch(text) or REF_SHORT_RE.fullmatch(text)
    if found is None:
        return None
    host, path, number = found.group(1), found.group(2), found.group(3)
    if any(part in ("", ".", "..") for part in path.split("/")):
        return None
    ref = f"{host.lower()}/{path}#{int(number)}"
    return ref if PR_REF_RE.fullmatch(ref) is not None else None


def label_value_ok(value: str) -> bool:
    """Whether ``value`` may follow ``pr=`` in an ``agent-spawn`` label (its pinned grammar)."""
    return PR_REF_RE.fullmatch(value) is not None and LABEL_VALUE_RE.fullmatch(value) is not None


def ref_host(ref: str) -> str:
    return ref.split("/", 1)[0].lower()


def ref_number(ref: str) -> int | None:
    tail = ref.rpartition("#")[2]
    return int(tail) if tail.isdigit() else None


# --- the counting rules ------------------------------------------------------------------------


@dataclass(frozen=True)
class ChainLink:
    """What the counting rule reads of one linked pull request."""

    pr_id: str
    manual: bool
    head_ref: str | None
    base_ref: str | None
    is_fork: bool  # unknown counts as a fork


def counting(links: Iterable[ChainLink], base: str | None) -> set[str]:
    """The ids of the counting pull requests: not from a fork and ``base_ref`` equal to ``base`` or
    to the ``head_ref`` of another counting one (iteratively); a manual link counts always."""
    items = list(links)
    counted = {link.pr_id for link in items if link.manual}
    changed = True
    while changed:
        changed = False
        heads = [(c.pr_id, c.head_ref) for c in items if c.pr_id in counted and c.head_ref]
        for link in items:
            if link.pr_id in counted or link.is_fork or link.base_ref is None:
                continue
            chained = any(
                other_id != link.pr_id and head == link.base_ref for other_id, head in heads
            )
            if (base is not None and link.base_ref == base) or chained:
                counted.add(link.pr_id)
                changed = True
    return counted


@dataclass(frozen=True)
class MergedLink:
    """What the landing rule reads of one linked pull request."""

    pr_id: str
    manual: bool
    state: str
    counts: bool
    head_ref: str | None
    base_ref: str | None
    merged_at: str | None  # a normalized timestamp, ``None`` when unknown


def landed_ids(links: Iterable[MergedLink], base: str | None) -> set[str]:
    """The merged pull requests that reached the base: a merged manual link; a merged counting one
    whose ``base_ref`` is ``base``; or one whose ``base_ref`` is the ``head_ref`` of another landed
    one that merged at the same time or later (a merge into a parent after the parent merged does
    not land). An unknown ``merged_at`` never lands through a parent."""
    merged = [m for m in links if m.state == "merged"]
    landed = {m.pr_id for m in merged if m.manual}
    landed |= {m.pr_id for m in merged if m.counts and base is not None and m.base_ref == base}
    changed = True
    while changed:
        changed = False
        for child in merged:
            if child.pr_id in landed or not child.counts or child.base_ref is None:
                continue
            for parent in merged:
                if (
                    parent.pr_id in landed
                    and parent.pr_id != child.pr_id
                    and parent.head_ref == child.base_ref
                    and parent.merged_at is not None
                    and child.merged_at is not None
                    and parent.merged_at >= child.merged_at
                ):
                    landed.add(child.pr_id)
                    changed = True
                    break
    return landed


def _facts(text: object) -> dict[str, Any] | None:
    if not isinstance(text, str):
        return None
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None  # pyright: ignore[reportUnknownVariableType]


def _chain_of(row: sqlite3.Row) -> ChainLink | None:
    facts = _facts(row["facts"])
    manual = row["tier"] == "manual"
    if facts is None and not manual:
        return None
    facts = facts or {}
    head, base = facts.get("head_ref"), facts.get("base_ref")
    return ChainLink(
        pr_id=str(row["pr_id"]),
        manual=manual,
        head_ref=head if isinstance(head, str) else None,
        base_ref=base if isinstance(base, str) else None,
        is_fork=facts.get("is_fork") is not False,
    )


def recompute_counts(conn: sqlite3.Connection, work_id: str) -> bool:
    """Set ``links.counts`` of the ``linked`` pull requests of ``work_id`` by the counting rule.
    A link with no stored facts (and not manual) keeps its value, a ``missing`` one is not judged
    itself (a pull request that is not there is neither counted nor dropped) but its stored facts
    still serve its children in the chain, a candidate or an ignored one never counts. Returns
    whether a row changed."""
    row = conn.execute("SELECT base FROM work_items WHERE id = ?", (work_id,)).fetchone()
    base = row[0] if row is not None and isinstance(row[0], str) else None
    cursor = conn.execute("SELECT * FROM links WHERE work_id = ?", (work_id,))
    cursor.row_factory = sqlite3.Row
    rows = cursor.fetchall()
    # a ``missing`` link still serves as a parent of the chain (its stored facts), but its own
    # ``counts`` is never written below
    linked = [r for r in rows if r["state"] in ("linked", "missing")]
    chain = [c for c in (_chain_of(r) for r in linked) if c is not None]
    counted = counting(chain, base)
    known = {c.pr_id for c in chain}
    changed = False
    for r in rows:
        pr_id = str(r["pr_id"])
        if r["state"] in ("candidate", "ignored"):
            want = 0
        elif r["state"] == "linked" and pr_id in known:
            want = 1 if pr_id in counted else 0
        else:
            continue
        if int(r["counts"]) != want:
            conn.execute(
                "UPDATE links SET counts = ? WHERE work_id = ? AND pr_id = ?",
                (want, work_id, pr_id),
            )
            changed = True
    return changed


# --- active work items ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Work:
    """The fields of an active work item that linking reads."""

    id: str
    key: str
    keys: tuple[str, ...]
    board: str | None
    repo: str | None
    branch: str | None
    base: str | None
    created: str | None
    phase: str
    agent_id: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Work:
        keys: list[str] = []
        for raw in [row["key"], *_list(row["requested_keys"])]:
            canonical = normalize_key(raw)
            if canonical is not None and canonical not in keys:
                keys.append(canonical)
        return cls(
            id=str(row["id"]),
            key=str(row["key"]),
            keys=tuple(keys),
            board=row["board"] if isinstance(row["board"], str) else None,
            repo=row["repo"] if isinstance(row["repo"], str) else None,
            branch=row["branch"] if isinstance(row["branch"], str) else None,
            base=row["base"] if isinstance(row["base"], str) else None,
            created=norm_ts(row["created"]),
            phase=str(row["phase"]),
            agent_id=agent_id_of(row),
        )


def _list(text: object) -> list[Any]:
    try:
        value = json.loads(text) if isinstance(text, str) and text else []
    except ValueError:
        return []
    return value if isinstance(value, list) else []  # pyright: ignore[reportUnknownVariableType]


def agent_id_of(row: sqlite3.Row) -> str | None:
    """The stored agent id of an item, when it fits the id grammar."""
    try:
        stored = json.loads(row["agent"]) if isinstance(row["agent"], str) else None
    except ValueError:
        return None
    found = stored.get("id") if isinstance(stored, dict) else None  # pyright: ignore[reportUnknownMemberType]
    return found if isinstance(found, str) and AGENT_ID_RE.fullmatch(found) else None


def active_in_repo(conn: sqlite3.Connection, repo: str) -> list[Work]:
    """Every active work item of ``repo`` (compared without regard to case), ordered by id."""
    cursor = conn.execute("SELECT * FROM work_items ORDER BY id")
    cursor.row_factory = sqlite3.Row
    works = [Work.from_row(r) for r in cursor.fetchall() if str(r["phase"]) in ACTIVE]
    return [w for w in works if w.repo is not None and w.repo.casefold() == repo.casefold()]


@dataclass(frozen=True)
class Verdict:
    """What the text of a list item points at: the tier and the work ids it names (two or more
    are ambiguous)."""

    tier: str | None = None
    owners: tuple[str, ...] = ()

    @property
    def ambiguous(self) -> bool:
        return len(self.owners) > 1


def classify(item: PrItem, works: Sequence[Work]) -> Verdict:
    """The tier evidence of ``item`` over the active work items of its repository: the recorded
    branch exactly (checked first), then a whole-token key in ``head.ref``, then in the title."""
    if item.head_ref is not None:
        exact = tuple(sorted(w.id for w in works if w.branch == item.head_ref))
        if exact:
            return Verdict("branch", exact)
    keyed = {w.id: w.keys for w in works}
    by_branch = match_work_items(item.head_ref, keyed)
    if by_branch.candidates:
        return Verdict("branch", by_branch.candidates)
    by_title = match_work_items(item.title, keyed)
    if by_title.candidates:
        return Verdict("title", by_title.candidates)
    return Verdict()


# --- authorship -----------------------------------------------------------------------------------


class WhoAmI:
    """The login of the user per host (``forgectl whoami --host``), asked once per host and run. A
    call that failed or answered with something unreadable is remembered for the rest of the run
    (``failed``) and is not a verdict: a claim stays ``unverified``. An answer without exactly one
    login for the host is definitive (``author_unknown``)."""

    def __init__(self, gateway: Gateway) -> None:
        self.gateway = gateway
        self._cache: dict[str, str | None] = {}
        self._failed: set[str] = set()

    def login(self, host: str) -> str | None:
        key = host.lower()
        if key not in self._cache:
            self._cache[key] = self._ask(key)
        return self._cache[key]

    def failed(self, host: str) -> bool:
        """Whether the call for ``host`` failed (as opposed to an answer without a login)."""
        return host.lower() in self._failed

    def _ask(self, host: str) -> str | None:
        if not host or not PR_REF_RE.fullmatch(host):
            return None
        try:
            result = self.gateway.call(
                "forgectl", ["--json", "whoami", f"--host={host}"], check=False
            )
        except LowerFailure:
            self._failed.add(host)
            return None
        data = result.data
        if result.exit_code not in (0, 12) or not isinstance(data, dict):
            self._failed.add(host)
            return None
        hosts = data.get("hosts")  # pyright: ignore[reportUnknownMemberType]
        found: list[str] = []
        for entry in hosts if isinstance(hosts, list) else []:  # pyright: ignore[reportUnknownVariableType]
            if not isinstance(entry, dict) or str(entry.get("host", "")).lower() != host:  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
                continue
            login = entry.get("login")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            if isinstance(login, str) and login:
                found.append(login)
        return found[0] if len(found) == 1 else None

    def why(self, item: PrItem) -> str | None:
        """``None`` when ``item`` is authored by the user's own account on its host."""
        if item.author is None:
            return "author_unknown"
        mine = self.login(host_of(item.repo))
        if mine is None:
            return "author_unknown"
        return None if mine.casefold() == item.author.casefold() else "author_not_me"

    def unreadable(self, item: PrItem) -> bool:
        """Whether ``why(item)`` is ``author_unknown`` because the call failed (not a verdict)."""
        return item.author is not None and self.failed(host_of(item.repo))


# --- the writes -----------------------------------------------------------------------------------


def _now() -> str:
    return durations.format_ts(durations.now())


def link_facts_json(item: PrItem) -> str:
    """The closed link facts of ``item`` as just read by ``show`` (``read_at`` is the internal
    read time, ``merged_at`` the internal merge time of the landing rule; the read side strips
    both)."""
    facts = facts_of(item, activity_at=item.updated_at)
    facts["read_at"] = _now()
    if item.state == "merged" and item.merged_at is not None:
        facts["merged_at"] = item.merged_at
    return json.dumps(facts, sort_keys=True, separators=(",", ":"))


def work_ref(row: sqlite3.Row, actor: str, decision_ids: Sequence[str]) -> WorkRef:
    return WorkRef(
        work_id=str(row["id"]),
        repo=str(row["repo"]),
        board=str(row["board"]),
        site=str(row["site"]),
        key=str(row["key"]),
        phase=str(row["phase"]),
        actor=actor,
        decision_ids=tuple(decision_ids),
    )


def enqueue_post_link(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    change: str,
    pr_id: str,
    *,
    actor: str,
    decision_ids: Sequence[str],
    state_dir: Path | None,
) -> None:
    """One ``post-link`` event, in the transaction of the change it reports."""
    payload = build_payload(
        "post-link", work_ref(row, actor, decision_ids), change=change, pr_ids=[pr_id]
    )
    outbox.enqueue(conn, "post-link", payload, state_dir=state_dir)


def candidate_hold(conn: sqlite3.Connection, work_id: str) -> attention.Hold | None:
    """The ``candidate_link`` attention of ``work_id``: its ``candidate`` links, none once each is
    linked or ignored."""
    ids = [
        str(r[0])
        for r in conn.execute(
            "SELECT pr_id FROM links WHERE work_id = ? AND state = 'candidate'", (work_id,)
        )
    ]
    return attention.candidate_link(ids)


def reconcile_candidates(
    conn: sqlite3.Connection, work_id: str, *, actor: str, state_dir: Path | None
) -> None:
    """Set or clear ``candidate_link`` (one ``post-attention`` per added ``pr_id``)."""
    attention_store.reconcile(
        conn,
        work_id,
        {"candidate_link": candidate_hold(conn, work_id)},
        actor=actor,
        state_dir=state_dir,
    )


@dataclass
class Outcome:
    """What one run of the tiers did for an item."""

    linked: list[str] = field(default_factory=lambda: [])
    candidates: list[str] = field(default_factory=lambda: [])
    rejected: list[str] = field(default_factory=lambda: [])
    changed: bool = False


class Linker:
    """The linking of one work item under its ticket lease. ``transaction`` opens a store
    transaction that holds the lease; ``report(work_id, code, message, mark=..., tool=...)`` is
    the failure callback of ``sync`` (``None`` for the commands, which raise instead)."""

    def __init__(
        self,
        *,
        conn: sqlite3.Connection,
        transaction: Transaction,
        gateway: Gateway,
        forge: Forge,
        whoami: WhoAmI,
        config: Mapping[str, Any],
        actor: str,
        decision_ids: Sequence[str] = (),
        state_dir: Path,
        report: Report | None = None,
    ) -> None:
        self.conn = conn
        self.transaction = transaction
        self.gateway = gateway
        self.forge = forge
        self.whoami = whoami
        self.config = config
        self.actor = actor
        self.decision_ids = list(decision_ids)
        self.state_dir = state_dir
        self.report = report
        self.call_failed = False  # a ``show`` of the current ``run_item`` failed (any tier)

    # --- helpers --------------------------------------------------------------------------------

    def _fail(self, work_id: str, exc: Exception, where: str) -> None:
        from .discovery import _failure  # the one place that maps a failure to a report call

        if self.report is not None:
            _failure(self.report, work_id, exc, where)

    def _rows(self, work_id: str) -> dict[str, sqlite3.Row]:
        cursor = self.conn.execute("SELECT * FROM links WHERE work_id = ?", (work_id,))
        cursor.row_factory = sqlite3.Row
        return {str(r["pr_id"]): r for r in cursor.fetchall()}

    def linked_elsewhere(
        self, work_id: str, pr_id: str, conn: sqlite3.Connection | None = None
    ) -> bool:
        found = (
            (conn or self.conn)
            .execute(
                "SELECT 1 FROM links WHERE pr_id = ? AND work_id != ? "
                "AND state IN ('linked', 'missing')",
                (pr_id, work_id),
            )
            .fetchone()
        )
        return found is not None

    def _chain(self, work_id: str) -> list[ChainLink]:
        return [
            c
            for r in self._rows(work_id).values()
            if r["state"] in ("linked", "missing") and (c := _chain_of(r)) is not None
        ]

    def chain_ends_at_base(self, work: Work, item: PrItem) -> bool:
        """Whether ``item`` would count: not from a fork, and its base chain ends at the base of
        ``work`` through the counting linked pull requests of the item."""
        if item.is_fork is not False or item.base_ref is None:
            return False
        probe = ChainLink(item.pr_id, False, item.head_ref, item.base_ref, False)
        chain = [c for c in self._chain(work.id) if c.pr_id != item.pr_id]
        return item.pr_id in counting([*chain, probe], work.base)

    def structural(self, work: Work, item: PrItem, *, same_head: bool = False) -> str | None:
        """Why ``item`` (as ``show`` printed it) cannot be linked whoever wrote it: ``wrong_repo``,
        ``fork`` or ``head_mismatch`` (only ``same_head``: the claimed tier)."""
        if work.repo is None or item.repo.casefold() != work.repo.casefold():
            return "wrong_repo"
        if item.is_fork is not False:
            return "fork"
        if same_head and (work.branch is None or item.head_ref != work.branch):
            return "head_mismatch"
        return None

    def timing(self, work: Work, item: PrItem) -> str | None:
        """``before_start`` (created before the work item, or not known) or ``base_chain``."""
        if work.created is None or item.created_at is None or item.created_at < work.created:
            return "before_start"
        if not self.chain_ends_at_base(work, item):
            return "base_chain"
        return None

    def eligible(self, work: Work, item: PrItem, *, same_head: bool = False) -> str | None:
        """Why ``item`` cannot be linked by an automatic tier, or ``None`` (``structural``, then
        ``timing``; the author is judged between them by the callers that know it)."""
        return self.structural(work, item, same_head=same_head) or self.timing(work, item)

    # --- the link write -------------------------------------------------------------------------

    def link(self, row: sqlite3.Row, item: PrItem, *, tier: str) -> str:
        """Record ``item`` as linked to the work item ``row`` (insert, or promote a candidate or an
        ignored link), count, fire ``post-link`` once and add the ``pr=`` label. Returns
        ``linked``, ``promoted``, ``unchanged`` (it is linked already) or ``linked_elsewhere``
        (another work item holds it, checked again inside the writing transaction). An audit pair
        brackets the write; when it cannot be written nothing is linked."""
        work_id = str(row["id"])
        existing = self._rows(work_id).get(item.pr_id)
        if existing is not None and existing["state"] in ("linked", "missing"):
            return "unchanged"
        attempt = Attempt.begin(
            self.state_dir,
            actor=self.actor,
            decision_id=self.decision_ids,
            target=work_id,
            action="link",
            inputs={"work_id": work_id, "pr_id": item.pr_id},
        )
        promoted = existing is not None and existing["state"] == "candidate"
        refused = False
        try:
            with self.transaction() as conn:
                if self.linked_elsewhere(work_id, item.pr_id, conn):
                    refused = True  # another work item linked it since the caller looked
                else:
                    self._write_link(conn, row, item, tier, existing is None)
        except BaseException:
            _finish(attempt, "failed", False)
            raise
        if refused:
            _finish(attempt, "failed", False, "not_linkable")
            return "linked_elsewhere"
        labelled = self._label(row, item.pr_id, item.pr, attempt) != "failed"
        _finish(
            attempt, "ok" if labelled else "partial", True, None if labelled else "label_failed"
        )
        return "promoted" if promoted else "linked"

    def _write_link(
        self, conn: sqlite3.Connection, row: sqlite3.Row, item: PrItem, tier: str, insert: bool
    ) -> None:
        work_id = str(row["id"])
        if insert:
            conn.execute(
                "INSERT INTO links(work_id, pr_id, repo_id, url, tier, facts, created, "
                "state, counts, label_synced, repo_display) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'linked', 1, 0, ?)",
                (
                    work_id,
                    item.pr_id,
                    item.repo_id,
                    item.pr,
                    tier,
                    link_facts_json(item),
                    _now(),
                    item.repo,
                ),
            )
        else:
            conn.execute(
                "UPDATE links SET state = 'linked', tier = ?, repo_id = ?, url = ?, "
                "facts = ?, created = ?, repo_display = ?, label_synced = 0 "
                "WHERE work_id = ? AND pr_id = ?",
                (
                    tier,
                    item.repo_id,
                    item.pr,
                    link_facts_json(item),
                    _now(),
                    item.repo,
                    work_id,
                    item.pr_id,
                ),
            )
        # the competing candidates of the other work items are over (their attention follows at
        # their next ``sync``)
        conn.execute(
            "DELETE FROM links WHERE pr_id = ? AND work_id != ? AND state = 'candidate'",
            (item.pr_id, work_id),
        )
        recompute_counts(conn, work_id)
        enqueue_post_link(
            conn,
            row,
            "link",
            item.pr_id,
            actor=self.actor,
            decision_ids=self.decision_ids,
            state_dir=self.state_dir,
        )

    def candidate(self, work_id: str, item: PrItem, *, tier: str) -> bool:
        """Record ``item`` as a ``candidate`` of the work item (no hook; the attention fires from
        ``sync``). A row that exists in any state is left as it is. Returns whether it was added."""
        if self._rows(work_id).get(item.pr_id) is not None:
            return False
        facts = facts_of(item, activity_at=item.updated_at)
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO links(work_id, pr_id, repo_id, url, tier, facts, created, state, "
                "counts, label_synced, repo_display) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'candidate', 0, 0, ?)",
                (
                    work_id,
                    item.pr_id,
                    item.repo_id,
                    item.pr,
                    tier,
                    json.dumps(facts, sort_keys=True, separators=(",", ":")),
                    _now(),
                    item.repo,
                ),
            )
        return True

    def drop_candidate(self, work_id: str, pr_id: str) -> bool:
        """Delete the ``candidate`` row; returns whether a row was removed."""
        with self.transaction() as conn:
            cursor = conn.execute(
                "DELETE FROM links WHERE work_id = ? AND pr_id = ? AND state = 'candidate'",
                (work_id, pr_id),
            )
        return cursor.rowcount > 0

    # --- the label ------------------------------------------------------------------------------

    def _skip_label(self, work_id: str, pr_id: str) -> None:
        """Record the label as skipped for good (``label_synced``): a torn-down agent or a value
        that agent-spawn would refuse. No audit pair, and no later call."""
        with self.transaction() as conn:
            conn.execute(
                "UPDATE links SET label_synced = 1 WHERE work_id = ? AND pr_id = ?",
                (work_id, pr_id),
            )

    def _label(self, row: sqlite3.Row, pr_id: str, pr: str, attempt: Attempt) -> str:
        """``agent-spawn label add <agent> pr=<pr>``. ``added`` when the label is in place;
        ``skipped`` when it never will be (a value outside the label grammar, or a torn-down
        agent: the link is marked label-synced); ``pending`` when no agent is stored
        (``sync`` adds it later); ``failed`` when the call failed."""
        agent_id = agent_id_of(row)
        if agent_id is None:
            return "pending"
        if not label_value_ok(pr):
            self._skip_label(str(row["id"]), pr_id)
            return "skipped"
        try:
            result = self.gateway.call(
                "agent-spawn",
                ["--json", "label", "add", agent_id, f"pr={pr}"],
                attempt=attempt,
                check=False,
            )
        except LowerFailure as exc:
            self._fail(str(row["id"]), exc, "label")
            return "failed"
        if result.exit_code == 10:  # a torn-down or unknown agent: never retried
            self._skip_label(str(row["id"]), pr_id)
            return "skipped"
        if result.exit_code != 0:
            self._fail(str(row["id"]), result.failure(), "label")
            return "failed"
        with self.transaction() as conn:
            conn.execute(
                "UPDATE links SET label_synced = 1 WHERE work_id = ? AND pr_id = ?",
                (str(row["id"]), pr_id),
            )
        return "added"

    def sync_labels(self, row: sqlite3.Row) -> int:
        """Add the ``pr=`` label of every ``linked`` pull request whose label is not in place, and
        remove the label of every ``ignored`` one whose removal is still pending, when the item
        has a stored agent. Returns the number of labels added."""
        if agent_id_of(row) is None:
            return 0
        work_id = str(row["id"])
        added = 0
        for pr_id, link in self._rows(work_id).items():
            if not link["url"]:
                continue
            url = str(link["url"])
            if link["state"] == "ignored" and link["label_synced"]:
                attempt = self._begin(work_id, pr_id, "unlink")
                done = self.remove_label(row, url, attempt, pr_id=pr_id)
                _finish(attempt, "ok" if done else "failed", done, None if done else "label_failed")
                continue
            if link["state"] != "linked" or link["label_synced"]:
                continue
            if not label_value_ok(url):  # no call and no audit pair for a skipped value
                self._skip_label(work_id, pr_id)
                continue
            attempt = self._begin(work_id, pr_id, "link")
            result = self._label(row, pr_id, url, attempt)
            if result == "failed":
                _finish(attempt, "failed", False, "label_failed")
            else:
                _finish(attempt, "ok", result == "added")
            added += 1 if result == "added" else 0
        return added

    def _begin(self, work_id: str, pr_id: str, action: str) -> Attempt:
        return Attempt.begin(
            self.state_dir,
            actor=self.actor,
            decision_id=self.decision_ids,
            target=work_id,
            action=action,
            inputs={"work_id": work_id, "pr_id": pr_id},
        )

    def remove_label(
        self, row: sqlite3.Row, pr: str, attempt: Attempt, *, pr_id: str | None = None
    ) -> bool:
        """``agent-spawn label remove`` (removing an absent pair is a no-op; exit 10 is as good as
        done). On success the pending marker (``label_synced``) of ``pr_id`` is cleared."""
        agent_id = agent_id_of(row)
        if agent_id is None:
            return True
        if label_value_ok(pr):  # a value outside the grammar was never added
            try:
                result = self.gateway.call(
                    "agent-spawn",
                    ["--json", "label", "remove", agent_id, f"pr={pr}"],
                    attempt=attempt,
                    check=False,
                )
            except LowerFailure as exc:
                self._fail(str(row["id"]), exc, "label")
                return False
            if result.exit_code not in (0, 10):
                self._fail(str(row["id"]), result.failure(), "label")
                return False
        if pr_id is not None:
            with self.transaction() as conn:
                conn.execute(
                    "UPDATE links SET label_synced = 0 WHERE work_id = ? AND pr_id = ?",
                    (str(row["id"]), pr_id),
                )
        return True

    # --- the tiers of one run -------------------------------------------------------------------

    def run_item(self, work_id: str, state: DiscoveryState) -> Outcome:
        """The ``claimed``, ``branch`` and ``title`` tiers for one work item in an Active phase,
        then the counting rule and the missing labels. Claims that wait for a parent are judged
        once more after the listing (the parent may be a ``branch`` link of this run)."""
        out = Outcome()
        self.call_failed = False
        row = workstore.load_item(self.conn, work_id)
        if row is None:
            return out
        work = Work.from_row(row)
        if work.phase not in ACTIVE or work.repo is None or work.board is None:
            return out
        deferred = self._claims(row, work, out, final=False)
        self._listed(row, work, state, out)
        if deferred:
            again = workstore.load_item(self.conn, work_id)
            if again is not None:
                self._claims(again, work, out, final=True)
        with self.transaction() as conn:
            out.changed = recompute_counts(conn, work_id) or out.changed
        fresh = workstore.load_item(self.conn, work_id)
        if fresh is not None:
            self.sync_labels(fresh)
        return out

    # claimed ------------------------------------------------------------------------------------

    def _claims(self, row: sqlite3.Row, work: Work, out: Outcome, *, final: bool) -> bool:
        """Judge the ``unverified`` claims. A claim whose base chain does not resolve is rejected
        (``base_chain``) only in the ``final`` pass and only when no call failed in this run (a
        failed ``show`` or ``whoami`` may be the parent that is missing); otherwise it stays
        ``unverified``. Returns whether claims were left for the final pass."""
        artifact = _facts(row["last_artifact"])
        prs: Any = artifact.get("prs") if artifact is not None else None
        if artifact is None or not isinstance(prs, list):
            return False
        entries: list[Any] = list(prs)  # pyright: ignore[reportUnknownArgumentType]
        todo = [
            i
            for i, e in enumerate(entries)
            if isinstance(e, dict) and e.get("verdict") == "unverified"  # pyright: ignore[reportUnknownMemberType]
        ][:MAX_CLAIMS]
        if not todo:
            return False
        rejected = _list(row["rejected_claims"])
        hosts = {host_of(r) for r in board_repos(self.config, work.board)}
        verdicts: dict[int, tuple[str, str]] = {}  # index -> (verdict, pr_id or why)
        failed_calls: set[int] = set()  # entries whose call failed: they go to the end
        waiting = list(todo)
        try:
            for _ in range(MAX_PASSES):
                progress = False
                still: list[int] = []
                for index in waiting:
                    try:
                        found = self._judge_claim(row, work, str(entries[index].get("url")), hosts)  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
                    except (LowerFailure, BadOutput) as exc:
                        self._fail(work.id, exc, "show")  # left unverified: judged again next run
                        failed_calls.add(index)
                        self.call_failed = True
                        continue
                    if found == ("retry", "base_chain"):
                        still.append(index)
                    elif found[0] == "unverified":  # whoami failed: no verdict
                        failed_calls.add(index)
                        self.call_failed = True
                    else:
                        verdicts[index] = found
                        progress = progress or found[0] == "linked"
                waiting = still
                if not waiting or not progress:
                    break
            if waiting and final and not failed_calls and not self.call_failed:
                for index in waiting:
                    verdicts[index] = ("rejected", "base_chain")
        finally:
            self._store_claims(
                row, work.id, artifact, entries, rejected, verdicts, failed_calls, out
            )
        return bool(waiting) and not final

    def _judge_claim(
        self, row: sqlite3.Row, work: Work, url: str, hosts: set[str]
    ) -> tuple[str, str]:
        """``("linked", pr_id)``, ``("rejected", why)``, ``("retry", "base_chain")`` or
        ``("unverified", why)`` (``whoami`` failed: no verdict, the next run asks again)."""
        ref = normalize_ref(url)
        if ref is None:
            return "rejected", "bad_reference"
        if ref_host(ref) not in hosts:
            return "rejected", "repo_not_mapped"
        shown = self.forge.show(ref)
        if shown is None:
            return "rejected", "not_found"
        if host_of(shown.repo) != ref_host(ref) or ref_number(shown.pr) != ref_number(ref):
            return "rejected", "wrong_repo"
        existing = self._rows(work.id).get(shown.pr_id)
        if existing is not None and existing["state"] == "ignored":
            return "rejected", "ignored"
        if existing is not None and existing["state"] in ("linked", "missing"):
            return "linked", shown.pr_id
        if self.linked_elsewhere(work.id, shown.pr_id):
            return "rejected", "linked_elsewhere"
        why = self.structural(work, shown, same_head=True)
        if why is None:
            why = self.whoami.why(shown)  # the author before the age and the chain
            if why == "author_unknown" and self.whoami.unreadable(shown):
                return "unverified", why
        if why is None:
            why = self.timing(work, shown)
        if why == "base_chain":
            return "retry", "base_chain"
        if why is not None:
            return "rejected", why
        if self.link(row, shown, tier="claimed") == "linked_elsewhere":
            return "rejected", "linked_elsewhere"
        return "linked", shown.pr_id

    def _store_claims(
        self,
        row: sqlite3.Row,
        work_id: str,
        artifact: dict[str, Any],
        entries: list[Any],
        rejected: list[Any],
        verdicts: Mapping[int, tuple[str, str]],
        failed_calls: set[int],
        out: Outcome,
    ) -> None:
        if not verdicts and not failed_calls:
            return
        claims = list(rejected)
        for index, (verdict, detail) in verdicts.items():
            entry = dict(entries[index])
            if verdict == "linked":
                entries[index] = {**entry, "verdict": "linked", "pr_id": detail}
                out.linked.append(detail)
                continue
            entries[index] = {**entry, "verdict": "rejected"}
            url = entry.get("url")
            if (
                isinstance(url, str)
                and len(claims) < MAX_REJECTED
                and not any(isinstance(c, dict) and c.get("url") == url for c in claims)  # pyright: ignore[reportUnknownMemberType]
            ):
                claims.append({"url": url, "why": detail})
            out.rejected.append(detail)
        # an entry whose call failed goes to the end, so persistent failures cannot starve the
        # claims behind them (at most ``MAX_CLAIMS`` are judged per run)
        ordered = [e for i, e in enumerate(entries) if i not in failed_calls]
        ordered += [entries[i] for i in sorted(failed_calls)]
        if not verdicts and ordered == entries:
            return
        with self.transaction() as conn:
            workstore.update_item(
                conn, work_id, last_artifact={**artifact, "prs": ordered}, rejected_claims=claims
            )
        out.changed = out.changed or bool(verdicts)

    # branch and title ---------------------------------------------------------------------------

    def _drop_stale(self, work: Work, state: DiscoveryState, out: Outcome) -> None:
        """Drop the ``candidate`` rows of ``work`` that cannot be right any more: the pull request
        is linked to another work item, is merged or closed, or is missing from a complete listing
        of the repository."""
        assert work.repo is not None
        complete = any(r.casefold() == work.repo.casefold() for r in state.complete)
        for pr_id, link in self._rows(work.id).items():
            if link["state"] != "candidate":
                continue
            item = state.items.get(pr_id)
            gone = item is None and complete
            closed = item is not None and item.state != "open"
            if (gone or closed or self.linked_elsewhere(work.id, pr_id)) and self.drop_candidate(
                work.id, pr_id
            ):
                out.changed = True

    def _listed(self, row: sqlite3.Row, work: Work, state: DiscoveryState, out: Outcome) -> None:
        assert work.repo is not None
        works = active_in_repo(self.conn, work.repo)
        if not any(w.id == work.id for w in works):
            return
        self._drop_stale(work, state, out)
        mine = self._rows(work.id)
        listed = [
            i
            for i in state.items.values()
            if i.repo.casefold() == work.repo.casefold()
            and (mine.get(i.pr_id) is None or mine[i.pr_id]["state"] == "candidate")
            and not self.linked_elsewhere(work.id, i.pr_id)
        ]
        listed.sort(key=lambda i: (i.created_at or "~", i.pr_id))
        verdicts = {i.pr_id: classify(i, works) for i in listed}
        # a link candidate is one whose evidence names exactly this work item through the branch
        sure = [
            i
            for i in listed
            if verdicts[i.pr_id].tier == "branch"
            and verdicts[i.pr_id].owners == (work.id,)
            and i.is_fork is False
        ]
        done: set[str] = set()
        # pr_id -> "skip" (never a candidate), "retry" (a call failed) or "candidate" (verified by
        # ``show``, but too old or its chain is not resolved yet)
        results: dict[str, str] = {}
        shown_at: dict[str, int] = {}  # pr_id -> number of links made when it was shown
        made = 0
        for _ in range(MAX_PASSES):
            progress = False
            for item in sure:
                if item.pr_id in done or results.get(item.pr_id) in ("skip", "retry"):
                    continue
                if shown_at.get(item.pr_id, -1) >= made:
                    continue  # shown already and nothing was linked since: the answer is the same
                if self.eligible(work, item) is not None:
                    continue
                shown_at[item.pr_id] = made
                result = self._link_listed(row, work, item)
                results[item.pr_id] = result
                if result == "linked":
                    done.add(item.pr_id)
                    out.linked.append(item.pr_id)
                    made += 1
                    progress = True
            if not progress:
                break
        out.changed = out.changed or bool(done)
        for item in listed:
            result = results.get(item.pr_id)
            if item.pr_id in done or result == "retry":
                continue
            verdict = verdicts[item.pr_id]
            if (
                result == "skip"
                or work.id not in verdict.owners
                or item.is_fork is not False
                or item.state != "open"
                or (result != "candidate" and self.whoami.why(item) is not None)
            ):
                # the evidence is gone, a fork, over, or another author's (never a candidate)
                if self.drop_candidate(work.id, item.pr_id):
                    out.changed = True
                continue
            if self.candidate(work.id, item, tier=verdict.tier or "title"):
                out.candidates.append(item.pr_id)
                out.changed = True

    def _link_listed(self, row: sqlite3.Row, work: Work, item: PrItem) -> str:
        """``show`` the pull request, judge the facts it printed and link it. Returns ``linked``;
        ``candidate`` (the facts of ``show`` leave it a candidate: older than the work item, or a
        base chain that does not resolve yet); ``skip`` (not linkable and not a candidate: another
        author, another repository, a fork, or not the pull request asked for); or ``retry`` (a
        call failed: nothing changes, the next run tries again)."""
        try:
            shown = self.forge.show(item.pr)
        except (LowerFailure, BadOutput) as exc:
            self._fail(work.id, exc, "show")
            self.call_failed = True
            return "retry"
        if shown is None or shown.pr_id != item.pr_id or host_of(shown.repo) != host_of(item.repo):
            return "skip"
        # the facts of ``show`` decide: the tier needs the same branch evidence and a clean chain
        verdict = classify(shown, active_in_repo(self.conn, work.repo or ""))
        if verdict.tier != "branch" or verdict.owners != (work.id,):
            return "skip"
        # the author is judged before the age and the chain: another author's is never a candidate
        if self.structural(work, shown) is not None:
            return "skip"
        if self.whoami.why(shown) is not None:
            self.call_failed = self.call_failed or self.whoami.unreadable(shown)
            return "skip"
        if self.timing(work, shown) is not None:
            return "candidate"
        written = self.link(row, shown, tier="branch")
        return "linked" if written in ("linked", "promoted") else "skip"


def _finish(attempt: Attempt, result: str, changed: bool | None, reason: str | None = None) -> None:
    try:
        attempt.finish(result, changed=changed, reason=reason)
    except StateError:
        pass  # a failed finish is a warning: the write stands
