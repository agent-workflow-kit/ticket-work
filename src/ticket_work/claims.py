"""Claims: claim, renewal, re-take and release against ticket-queue, and the claims sync step.

Rules: docs/interface.md, Claim release rules, Phase scope, Sync order (step Claims),
Stale and diverged work and Concurrency. The claim state of a work item has one owner:
``work_items.cleanup_claim`` (``held`` or ``released``). Renewal, re-take and the orphan sweep all
read and write it through ``store_claim`` and ``mark_released`` below, so they agree.

Layers
    * Pure data and math: ``RELEASE_TABLE`` and ``decide`` (the release table), ``needs_renewal``
      (the TTL math, against the one clock ``durations.now``), ``refused_query``.
    * ``Claims``: the ticket-queue calls (``claim``, ``next_claim``, ``release``,
      ``holder_claims``). Every write begins an audit ``Attempt`` first (a failed begin means
      nothing is sent; a failed finish is only a warning). The outcome of a write that may have
      been sent without an answer is learned from ``claims --holder``, never guessed.
    * Store writers (``store_claim``, ``mark_released``, ``apply_moved``): they take the
      connection of a ``store.transaction(lease)`` the caller holds.
    * ``run_step``: the sync step "Claims" (renew, re-take, release, orphan sweep), one item at a
      time under the ticket lease. The commands that call it (``sync``, ``start``) belong to other
      issues.

A claim is never released unless its holder is this store's holder: ``release`` always passes
``--holder`` and never ``--force``, and the sweep skips every listed entry of another holder.
"""

from __future__ import annotations

import enum
import json
import re
import sqlite3
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Final

from . import attention_store, durations, scope
from .attention import AttentionError, Trigger
from .audit import Attempt
from .exits import CallContext, LowerOutcome, Subject, map_lower
from .gateway import Gateway, LowerFailure, LowerResult
from .leases import Lease, Leases
from .sanitize import sanitize_text
from .statedir import StateError
from .store import Store

KEY_RE: Final = re.compile(r"[A-Za-z][A-Za-z0-9_]*-[0-9]+")
SITE_RE: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}")
REASON_RE: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")
MAX_REFUSED_KEYS: Final = 19  # start.scan_limit (20 at most) minus one
MAX_ENTRIES: Final = 10_000
LEASE_KIND: Final = "ticket"
CLAIM_STATES: Final = frozenset({"ok", "done", "gone", "reassigned", "moved"})
# Reasons of a refused claim (Sync order, step Claims): the claim cannot be taken again.
DIVERGED_REASONS: Final = frozenset({"gone", "hidden"})


class ClaimError(ValueError):
    """An argument that must never reach ticket-queue's argv."""


# --- the release table (pure data) --------------------------------------------------------------


class ReleaseMode(enum.Enum):
    PLAIN = "plain"  # ``release``
    FAILED = "failed"  # ``release --failed``
    NONE = "none"  # the claim belongs to the item: nothing is released


class Outcome(enum.Enum):
    """One row of the Claim release rules table (the row's first column, as a closed set)."""

    HUMAN_BEFORE_APPLY = "human_before_apply"  # human refusal or lower failure before step 10,
    # a decline, a hook veto, a rejected or expired pending start, a diverged ticket, a restart
    # refusal
    AUTO_PERMANENT = "auto_permanent"  # start --auto: permanent refusal or failure after its claim
    AUTO_ALREADY_STARTED = "auto_already_started"  # start --auto: already_started after the claim
    TRANSIENT_BEFORE_APPLY = "transient_before_apply"  # transient failure before step 10
    FAILURE_AFTER_WRITE = "failure_after_write"  # a failure after a write landed (restore flow)
    FOUND_FINISHED_ITEM = "found_finished_item"  # keyless refusal: item stopped, failed, merged
    FOUND_ACTIVE_ITEM = "found_active_item"  # keyless refusal: item in an Active phase
    CLEANUP_DONE = "cleanup_done"  # sync Cleanup: the teardown is done or not needed


@dataclass(frozen=True)
class Row:
    mode: ReleaseMode
    refused_key: bool  # the key goes on the run's refused-key list (only under ``--auto``)
    ends_run: bool  # the ``--auto`` run ends instead of claiming the next candidate


RELEASE_TABLE: Final[Mapping[Outcome, Row]] = {
    Outcome.HUMAN_BEFORE_APPLY: Row(ReleaseMode.PLAIN, False, False),
    Outcome.AUTO_PERMANENT: Row(ReleaseMode.FAILED, True, False),
    Outcome.AUTO_ALREADY_STARTED: Row(ReleaseMode.PLAIN, True, False),
    Outcome.TRANSIENT_BEFORE_APPLY: Row(ReleaseMode.PLAIN, False, True),
    Outcome.FAILURE_AFTER_WRITE: Row(ReleaseMode.FAILED, False, False),
    # "as the rows above (the claim is this call's)": a plain release, and under --auto the
    # key goes on the refused-key list and the run goes on
    Outcome.FOUND_FINISHED_ITEM: Row(ReleaseMode.PLAIN, True, False),
    # the claim belongs to the item and is never released by a refusal
    Outcome.FOUND_ACTIVE_ITEM: Row(ReleaseMode.NONE, True, False),
    # Cleanup of a merged item: a plain release, never ``--failed`` and never ``--force``
    Outcome.CLEANUP_DONE: Row(ReleaseMode.PLAIN, False, False),
}


@dataclass(frozen=True)
class Decision:
    mode: ReleaseMode
    refused_key: bool
    run_ends: bool


def decide(
    outcome: Outcome,
    *,
    auto: bool = False,
    transient: bool = False,
    retryable: bool = False,
    human_canceled: bool = False,
    own_crash: bool = False,
) -> Decision:
    """The release decision of ``outcome``. ``transient`` is the lower error's retry class,
    ``retryable`` its ``details.retryable``; they, a job a human canceled and ticket-work's own
    crash turn the release after a landed write into a plain one. ``refused_key`` and
    ``run_ends`` matter only for an ``auto`` run."""
    row = RELEASE_TABLE[outcome]
    mode = row.mode
    if outcome is Outcome.FAILURE_AFTER_WRITE and (
        transient or retryable or human_canceled or own_crash
    ):
        mode = ReleaseMode.PLAIN
    return Decision(mode, auto and row.refused_key, auto and row.ends_run)


def refused_query(keys: Iterable[str]) -> str | None:
    """``key NOT IN ('A-1', ...)`` for the run's refused-key list (``None`` when empty).

    Each key must be a bare canonical key exactly as the claim output reported it (never
    ``site:KEY``); it is validated before the query is built (the key pattern admits no quote).
    More than ``MAX_REFUSED_KEYS`` distinct keys is a bug of the caller (``ClaimError``)."""
    seen: list[str] = []
    for key in keys:
        if not isinstance(key, str) or KEY_RE.fullmatch(key) is None:
            raise ClaimError("a refused key is not a bare ticket key")
        if key not in seen:
            seen.append(key)
    if len(seen) > MAX_REFUSED_KEYS:
        raise ClaimError("too many refused keys")
    if not seen:
        return None
    quoted = ", ".join(f"'{key}'" for key in seen)
    return f"key NOT IN ({quoted})"


# --- parsing the (untrusted) ticket-queue output ------------------------------------------------


def parse_ts(value: object) -> datetime | None:
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


@dataclass(frozen=True)
class Entry:
    """One live claim of ``claims --holder`` (a hidden entry has only its keys)."""

    site: str
    key: str
    requested_keys: tuple[str, ...]
    holder: str | None
    claimed_at: datetime | None
    renewed_at: datetime | None
    expires_at: datetime | None
    ttl_s: int | None
    state: str | None
    hidden: bool
    # the name of the ticket's status as ticket-queue last refreshed it (``ticket.status.name``);
    # compared with ``last_written_status`` only, never stored or printed
    ticket_status: str | None = None

    def keys(self) -> frozenset[str]:
        return frozenset({self.key.upper(), *(k.upper() for k in self.requested_keys)})


def _str(value: object, pattern: re.Pattern[str]) -> str | None:
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def parse_entry(raw: object) -> Entry | None:
    """An ``Entry`` from one element of ``claims``, ``None`` when it is not well formed."""
    if not isinstance(raw, dict):
        return None
    data: dict[str, Any] = raw  # pyright: ignore[reportUnknownVariableType]
    site = _str(data.get("site"), SITE_RE)
    key = _str(data.get("key"), KEY_RE)
    if site is None or key is None:
        return None
    requested_raw = data.get("requested_keys")
    requested = tuple(
        k
        for k in (requested_raw if isinstance(requested_raw, list) else [])  # pyright: ignore[reportUnknownVariableType]
        if isinstance(k, str) and KEY_RE.fullmatch(k)
    )
    holder = data.get("holder")
    state = data.get("ticket_state")
    ticket = data.get("ticket")
    status = ticket.get("status") if isinstance(ticket, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    status_name = status.get("name") if isinstance(status, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    return Entry(
        site=site,
        key=key,
        requested_keys=requested[:20],
        holder=holder if isinstance(holder, str) else None,
        claimed_at=parse_ts(data.get("claimed_at")),
        renewed_at=parse_ts(data.get("renewed_at")),
        expires_at=parse_ts(data.get("expires_at")),
        ttl_s=_int(data.get("ttl_s")),
        state=state if isinstance(state, str) and state in CLAIM_STATES else None,
        hidden=data.get("hidden") is True,
        ticket_status=status_name if isinstance(status_name, str) and status_name else None,
    )


@dataclass(frozen=True)
class Listing:
    entries: tuple[Entry, ...]
    complete: bool


def parse_listing(data: object) -> Listing:
    """The ``claims`` document. Malformed entries are dropped; ``complete`` is true only when
    the document says so (an incomplete listing proves nothing about a missing claim)."""
    if not isinstance(data, dict):
        return Listing((), False)
    doc: dict[str, Any] = data  # pyright: ignore[reportUnknownVariableType]
    raw = doc.get("claims")
    if not isinstance(raw, list):
        return Listing((), False)
    items: list[Any] = raw[:MAX_ENTRIES]  # pyright: ignore[reportUnknownVariableType]
    entries = tuple(e for e in map(parse_entry, items) if e is not None)
    return Listing(entries, doc.get("complete") is True and len(entries) == len(items))


def needs_renewal(entry: Entry, renew_below: float, now: datetime) -> bool:
    """True when less than ``renew_below`` of the TTL remains at ``now``. A claim whose life
    cannot be judged (a hidden entry, no expiry) is renewed."""
    if entry.expires_at is None:
        return True
    ttl = float(entry.ttl_s) if entry.ttl_s is not None else None
    if ttl is None and entry.renewed_at is not None:
        ttl = (entry.expires_at - entry.renewed_at).total_seconds()
    if ttl is None or ttl <= 0:
        return True
    return (entry.expires_at - now).total_seconds() < renew_below * ttl


def stored_claim(claim: object) -> dict[str, str] | None:
    """The ``{expires_at, renewed_at, state}`` stored on the work item (``schemas/defs.json``
    ``claim``), from ticket-queue's claim object; ``None`` when it does not fit."""
    if not isinstance(claim, dict):
        return None
    data: dict[str, Any] = claim  # pyright: ignore[reportUnknownVariableType]
    out: dict[str, str] = {}
    for name in ("expires_at", "renewed_at"):
        value = data.get(name)
        if not durations.is_ts(value) or parse_ts(value) is None:
            return None
        out[name] = str(value)
    state = data.get("ticket_state")
    if not isinstance(state, str) or state not in CLAIM_STATES:
        return None
    out["state"] = state
    return out


# --- the ticket-queue calls ---------------------------------------------------------------------


@dataclass(frozen=True)
class Call:
    """One ticket-queue call. ``unknown``: the request may have been sent and no answer came."""

    outcome: LowerOutcome | None
    result: LowerResult | None
    failure: LowerFailure | None
    unknown: bool
    warnings: tuple[str, ...] = ()

    @property
    def reason(self) -> str | None:
        """The lower reason of a refusal (snake_case, checked by the gateway)."""
        if self.outcome is not None and self.outcome.error is not None:
            reason = self.outcome.error.get("reason")
            return reason if isinstance(reason, str) and REASON_RE.fullmatch(reason) else None
        return None


@dataclass(frozen=True)
class ClaimResult:
    """``status``: ``held`` (``claim`` is ticket-queue's claim object), ``refused`` (exit 20,
    ``reason`` is the lower reason), ``empty`` (``next`` had no candidate) or ``failed``
    (``unresolved``: the truth could not be learned). ``recovered``: the answer was lost and
    ``claims --holder`` showed the claim."""

    status: str
    call: Call
    claim: dict[str, Any] | None = None
    renewed: bool | None = None
    reason: str | None = None
    recovered: bool = False
    ambiguous: tuple[Entry, ...] = ()

    @property
    def held(self) -> bool:
        return self.status == "held"


@dataclass(frozen=True)
class ReleaseResult:
    """``status``: ``released``, ``unchanged`` (nothing was claimed), ``refused`` (exit 20: the
    claim is not this holder's, so nothing of ours is left) or ``failed`` (still held)."""

    status: str
    mode: ReleaseMode
    call: Call
    recovered: bool = False

    @property
    def gone(self) -> bool:
        """True when this holder holds no claim on the ticket any more."""
        return self.status != "failed"


class Claims:
    """ticket-queue claim operations for one holder (docs/interface.md, Holder)."""

    def __init__(
        self,
        gateway: Gateway,
        state_dir: Path,
        holder: str,
        *,
        actor: str,
        ttl: str | None = None,
        renew_below: float = 0.5,
        orphan_after: timedelta = timedelta(minutes=15),
        decision_ids: Sequence[str] = (),
    ) -> None:
        if ttl is not None and durations.parse_duration(ttl) is None:
            raise ClaimError("claim.ttl is not a duration")
        if not 0 < renew_below <= 1:
            raise ClaimError("claim.renew_below is outside (0, 1]")
        self.gateway = gateway
        self.state_dir = state_dir
        self.holder = holder
        self.actor = actor
        self.ttl = ttl
        self.renew_below = renew_below
        self.orphan_after = orphan_after
        self.decision_ids = list(decision_ids)

    @classmethod
    def from_config(
        cls, config: Any, gateway: Gateway, state_dir: Path, holder: str, *, actor: str
    ) -> Claims:
        """From a ``config.Config``: the ``claim.*`` settings."""
        orphan = durations.parse_duration(str(config.effective("claim.orphan_after")))
        if orphan is None:
            raise ClaimError("claim.orphan_after is not a duration")
        return cls(
            gateway,
            state_dir,
            holder,
            actor=actor,
            ttl=config.effective("claim.ttl"),
            renew_below=float(config.effective("claim.renew_below")),
            orphan_after=orphan,
        )

    # --- argv and the one write path ----------------------------------------------------------

    def _common(self) -> list[str]:
        return ["--json", "--actor", self.actor]

    @staticmethod
    def _check(site: str, key: str) -> None:
        if SITE_RE.fullmatch(site) is None or KEY_RE.fullmatch(key) is None:
            raise ClaimError("not a site and key ticket-queue can be asked about")

    def _send(
        self,
        args: list[str],
        *,
        action: str,
        target: str,
        work_id: str | None,
        expected: Collection[int] = (0, 10, 11, 13, 20, 21, 22),
        claim_key: str | None = None,
    ) -> Call:
        """One write: begin the attempt (a ``StateError`` here means nothing was sent), call
        ticket-queue, finish the attempt (a failure to finish is a warning). With ``claim_key``
        an exit 0 whose document has no usable claim object under that key is an unknown outcome
        (the write landed, the answer cannot be stored)."""
        attempt = Attempt.begin(
            self.state_dir,
            actor=self.actor,
            decision_id=self.decision_ids,
            target=target,
            action=action,
            inputs={} if work_id is None else {"work_id": work_id},
        )
        warnings: list[str] = []
        try:
            result = self.gateway.call("ticket-queue", args, attempt=attempt, check=False)
        except LowerFailure as exc:
            # a missing tool or working directory never sent anything; the rest may have
            unknown = exc.transient
            self._finish(
                attempt, "unknown" if unknown else "failed", None if unknown else False, warnings
            )
            return Call(None, None, exc, unknown, tuple(warnings))
        outcome = map_lower(result, CallContext(subject=Subject.NAMED))
        data: Any = result.data
        if result.exit_code == 0 and (
            not isinstance(data, dict)
            or (claim_key is not None and stored_claim(data.get(claim_key)) is None)
        ):
            self._finish(attempt, "unknown", None, warnings)
            return Call(outcome, result, None, True, tuple(warnings))
        if result.exit_code == 0:
            # a release answered ``unchanged: true`` changed nothing
            changed = not (action == "claim_release" and data.get("unchanged"))
            self._finish(attempt, "ok", changed, warnings)
            return Call(outcome, result, None, False, tuple(warnings))
        call = Call(outcome, result, None, result.exit_code not in expected)
        if call.unknown:
            self._finish(attempt, "unknown", None, warnings)
        else:
            self._finish(attempt, "failed", False, warnings, call.reason)
        return Call(outcome, result, None, call.unknown, tuple(warnings))

    @staticmethod
    def _finish(
        attempt: Attempt,
        result: str,
        changed: bool | None,
        warnings: list[str],
        reason: str | None = None,
    ) -> None:
        try:
            attempt.finish(result, changed=changed, reason=reason)
        except StateError:
            warnings.append("audit_finish_failed")  # the caller surfaces it; the write stands

    # --- reads --------------------------------------------------------------------------------

    def holder_claims(self) -> Listing:
        """``claims --holder <holder>``: a failure raises ``LowerFailure``. Entries of another
        holder (a misbehaving lower tool) are dropped."""
        result = self.gateway.call(
            "ticket-queue", ["claims", "--holder", self.holder, *self._common()]
        )
        listing = parse_listing(result.data)
        mine = tuple(e for e in listing.entries if e.holder in (None, self.holder))
        return Listing(mine, listing.complete)

    def _find(self, site: str, key: str) -> tuple[Entry | None, bool]:
        """The own claim on ``site``/``key`` and whether the listing was trustworthy."""
        try:
            listing = self.holder_claims()
        except LowerFailure:
            return None, False
        wanted = key.upper()
        for entry in listing.entries:
            if entry.site == site and wanted in entry.keys():
                return entry, listing.complete
        return None, listing.complete

    # --- claim, renew, re-take ----------------------------------------------------------------

    def claim(
        self, site: str, key: str, *, renew: bool = False, work_id: str | None = None
    ) -> ClaimResult:
        """``claim KEY`` (a first claim or a re-take), or with ``renew`` ``claim KEY --renew``.

        A lost answer is resolved with ``claims --holder``: a claim shown there is ``held``
        (``recovered``); with no entry the result is ``failed`` and resolved (retry is safe)."""
        self._check(site, key)
        wid = work_id or f"{site}:{key.upper()}"
        args = ["claim", key, "--site", site, "--holder", self.holder]
        if self.ttl is not None:
            args += ["--ttl", self.ttl]
        if renew:
            args.append("--renew")
        call = self._send(
            [*args, *self._common()],
            action="claim_renew" if renew else "claim",
            target=wid,
            work_id=wid,
            claim_key="claim",
        )
        if not call.unknown:
            return self._claim_result(call)
        entry, trusted = self._find(site, key)
        if entry is not None:
            return ClaimResult(
                "held", call, _entry_claim(entry, self.holder), None, None, recovered=True
            )
        return ClaimResult("failed", call, reason=None, recovered=trusted)

    def next_claim(
        self,
        *,
        board: str | None = None,
        refused_keys: Iterable[str] = (),
        owned: Collection[str] = (),
    ) -> ClaimResult:
        """``next --claim``: the top eligible ticket, claimed. ``owned`` is the set of work ids
        that already hold a claim (``held_work_ids``).

        After an unknown outcome ``claims --holder`` shows the truth: no claim of this holder
        beyond ``owned`` (an item's own claim, under any key it was requested with) that was
        claimed at or after the instant just before the call (the clock ``durations.now``) means
        nothing was claimed (``failed``, retry is safe); exactly one is the claim of this call
        (used as it is); several are returned in ``ambiguous`` and left to the orphan sweep.
        Residual window: a claim the same holder takes concurrently after this call began (a
        second ``start``) looks the same; the lease ordering of ``start`` (issue #24) owns it."""
        args = ["next", "--claim", "--holder", self.holder]
        if board is not None:
            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", board) is None:
                raise ClaimError("not a board name")
            args += ["--board", board]
        query = refused_query(refused_keys)
        if query is not None:
            args += ["--query", query]
        if self.ttl is not None:
            args += ["--ttl", self.ttl]
        # ticket-queue truncates claimed_at to the second: floor the baseline the same way, or a
        # claim landed in the call's own second would look older than the call
        started = durations.now().replace(microsecond=0)
        call = self._send(
            [*args, *self._common()],
            action="claim",
            target="next",
            work_id=None,
            claim_key="claim",
        )
        if not call.unknown:
            if call.outcome is not None and call.outcome.kind == "nothing_to_start":
                return ClaimResult("empty", call)
            return self._claim_result(call, key="claim")
        try:
            listing = self.holder_claims()
        except LowerFailure:
            return ClaimResult("failed", call)
        known = {w.upper() for w in owned}
        unowned = tuple(
            e
            for e in listing.entries
            if not e.hidden and not any(f"{e.site}:{k}".upper() in known for k in e.keys())
        )
        fresh = tuple(e for e in unowned if e.claimed_at is not None and e.claimed_at >= started)
        undated = tuple(e for e in unowned if e.claimed_at is None)
        if not listing.complete:
            return ClaimResult("failed", call)
        if undated:
            # an entry whose age cannot be told might be this call's claim: never drop it silently
            return ClaimResult("failed", call, ambiguous=(*fresh, *undated))
        if len(fresh) == 1:
            return ClaimResult(
                "held", call, _entry_claim(fresh[0], self.holder), None, recovered=True
            )
        if not fresh:
            return ClaimResult("failed", call, recovered=True)
        return ClaimResult("failed", call, ambiguous=fresh)

    @staticmethod
    def _claim_result(call: Call, key: str = "claim") -> ClaimResult:
        result, outcome = call.result, call.outcome
        if result is None or outcome is None:
            return ClaimResult("failed", call)
        if outcome.ok:
            data = result.data
            claim = data.get(key) if isinstance(data, dict) else None  # pyright: ignore[reportUnknownVariableType]
            if not isinstance(claim, dict) or stored_claim(claim) is None:
                return ClaimResult("failed", call)
            renewed = data.get("renewed")  # pyright: ignore[reportUnknownVariableType, reportUnknownMemberType]
            return ClaimResult(
                "held",
                call,
                claim,
                renewed if isinstance(renewed, bool) else None,  # pyright: ignore[reportUnknownVariableType]
            )
        if result.exit_code == 20:
            return ClaimResult("refused", call, reason=call.reason or "refused")
        return ClaimResult("failed", call, reason=call.reason)

    # --- release ------------------------------------------------------------------------------

    def release(
        self,
        site: str,
        key: str,
        mode: ReleaseMode = ReleaseMode.PLAIN,
        *,
        work_id: str | None = None,
    ) -> ReleaseResult:
        """``release KEY --holder H`` (``--failed`` for ``ReleaseMode.FAILED``), never
        ``--force``. ``ReleaseMode.NONE`` sends nothing. A lost answer is resolved with
        ``claims --holder``: no entry means released."""
        if mode is ReleaseMode.NONE:
            return ReleaseResult("unchanged", mode, Call(None, None, None, False))
        self._check(site, key)
        wid = work_id or f"{site}:{key.upper()}"
        args = ["release", key, "--site", site, "--holder", self.holder]
        if mode is ReleaseMode.FAILED:
            args.append("--failed")
        call = self._send([*args, *self._common()], action="claim_release", target=wid, work_id=wid)
        if call.unknown:
            entry, trusted = self._find(site, key)
            if trusted and entry is None:
                return ReleaseResult("released", mode, call, recovered=True)
            return ReleaseResult("failed", mode, call)
        result = call.result
        if result is not None and result.exit_code == 0:
            data = result.data
            unchanged = isinstance(data, dict) and data.get("unchanged") is True  # pyright: ignore[reportUnknownMemberType]
            return ReleaseResult("unchanged" if unchanged else "released", mode, call)
        if result is not None and result.exit_code == 20:
            return ReleaseResult("refused", mode, call)
        return ReleaseResult("failed", mode, call)


def _entry_claim(entry: Entry, holder: str) -> dict[str, Any]:
    """A claim object rebuilt from a listing entry (a recovered claim has no answer to copy)."""

    def ts(moment: datetime | None) -> str | None:
        return durations.format_ts(moment) if moment is not None else None

    return {
        "key": entry.key,
        "site": entry.site,
        "requested_keys": list(entry.requested_keys),
        "holder": entry.holder or holder,
        "claimed_at": ts(entry.claimed_at),
        "renewed_at": ts(entry.renewed_at),
        "expires_at": ts(entry.expires_at),
        "ttl_s": entry.ttl_s,
        "ticket_state": entry.state,
    }


# --- store writers (inside ``store.transaction(lease)``) ----------------------------------------


def held_work_ids(conn: sqlite3.Connection) -> set[str]:
    """Work ids whose ``cleanup.claim`` is ``held``, and the work id (``SITE:KEY``, the key in
    upper case) of the current key and of every requested key of each: a listing shows the
    canonical key of a moved claim, which the typed work id does not name."""
    ids: set[str] = set()
    rows = conn.execute(
        "SELECT id, site, key, requested_keys FROM work_items WHERE cleanup_claim = 'held'"
    )
    for work_id, site, key, raw in rows:
        ids.add(work_id)
        try:
            requested = json.loads(raw)
        except (TypeError, ValueError):
            requested = []
        names: list[Any] = [key, *(requested if isinstance(requested, list) else [])]  # pyright: ignore[reportUnknownVariableType]
        ids.update(f"{site}:{k.upper()}" for k in names if isinstance(k, str))
    return ids


def _require_transaction(conn: sqlite3.Connection) -> None:
    if not conn.in_transaction:
        raise StateError("no_transaction", "claim state is written inside a store transaction")


def store_claim(
    conn: sqlite3.Connection, work_id: str, claim: object, *, now: str | None = None
) -> None:
    """Record that the claim is held: ``cleanup.claim: held`` and the stored claim object. The
    ``updated`` time moves only when the item was not holding before (a renewal is not news)."""
    _require_transaction(conn)
    stamp = now or durations.format_ts(durations.now())
    fitted = stored_claim(claim)
    text = None if fitted is None else json.dumps(fitted, sort_keys=True, separators=(",", ":"))
    conn.execute(
        "UPDATE work_items SET claim = ?, "
        "updated = CASE WHEN cleanup_claim = 'held' THEN updated ELSE ? END, "
        "cleanup_claim = 'held' WHERE id = ?",
        (text, stamp, work_id),
    )


def mark_released(conn: sqlite3.Connection, work_id: str, *, now: str | None = None) -> None:
    """Record that this store holds no claim on the item: ``cleanup.claim: released``."""
    _require_transaction(conn)
    stamp = now or durations.format_ts(durations.now())
    conn.execute(
        "UPDATE work_items SET claim = NULL, cleanup_claim = 'released', updated = ? WHERE id = ?",
        (stamp, work_id),
    )


def apply_moved(conn: sqlite3.Connection, work_id: str, canonical_key: str) -> None:
    """A moved ticket: ``key`` takes the canonical key and the old one joins ``requested_keys``
    (the work id never changes)."""
    _require_transaction(conn)
    row = conn.execute(
        "SELECT key, requested_keys FROM work_items WHERE id = ?", (work_id,)
    ).fetchone()
    if row is None or KEY_RE.fullmatch(canonical_key) is None:
        return
    old, raw = row
    try:
        requested = json.loads(raw)
    except ValueError:
        requested = []
    if not isinstance(requested, list):
        requested = []
    merged: list[str] = []
    for k in [*requested, old]:  # pyright: ignore[reportUnknownVariableType]
        if isinstance(k, str) and k.upper() != canonical_key.upper() and k not in merged:
            merged.append(k)
    conn.execute(
        "UPDATE work_items SET key = ?, requested_keys = ? WHERE id = ?",
        (canonical_key.upper(), json.dumps(merged[:20]), work_id),
    )


# --- the sync step "Claims" ---------------------------------------------------------------------


@dataclass
class StepReport:
    """What the step did. ``errors`` are ``{work_id, code, message}``; a failed item does not
    stop the others."""

    released: int = 0
    renewed: list[str] = field(default_factory=lambda: [])
    retaken: list[str] = field(default_factory=lambda: [])
    lost: list[str] = field(default_factory=lambda: [])
    diverged: list[str] = field(default_factory=lambda: [])
    lease_held: list[str] = field(default_factory=lambda: [])
    errors: list[dict[str, Any]] = field(default_factory=lambda: [])


@dataclass(frozen=True)
class _Item:
    id: str
    site: str
    key: str
    requested: tuple[str, ...]
    phase: str
    cleanup_claim: str
    updated: datetime | None

    def keys(self) -> frozenset[str]:
        return frozenset({self.key.upper(), *(k.upper() for k in self.requested)})


_ITEM_COLUMNS = "id, site, key, requested_keys, phase, cleanup_claim, updated"


def _item_of(row: Sequence[Any]) -> _Item:
    try:
        requested = json.loads(row[3])
    except (TypeError, ValueError):
        requested = []
    names = tuple(k for k in requested if isinstance(k, str)) if isinstance(requested, list) else ()  # pyright: ignore[reportUnknownVariableType]
    return _Item(row[0], row[1], row[2], names, row[4], row[5], parse_ts(row[6]))


def _load_item(store: Store, work_id: str) -> _Item | None:
    row = store.conn.execute(
        f"SELECT {_ITEM_COLUMNS} FROM work_items WHERE id = ?", (work_id,)
    ).fetchone()
    return None if row is None else _item_of(row)


def _code(exc: Exception) -> str:
    if isinstance(exc, ClaimError):
        return "invalid_claim"  # a stored site or key ticket-queue cannot be asked about
    value = getattr(exc, "reason", None) or getattr(exc, "code", None)
    return value if isinstance(value, str) and REASON_RE.fullmatch(value) else "lower_failed"


def _error(report: StepReport, work_id: str | None, code: str, message: str) -> None:
    report.errors.append({"work_id": work_id, "code": code, "message": message})


def _site_rows(store: Store, site: str) -> list[Any]:
    return store.conn.execute(
        f"SELECT {_ITEM_COLUMNS} FROM work_items WHERE site = ?", (site,)
    ).fetchall()


def _matches(item: _Item, entry: Entry) -> bool:
    return item.site == entry.site and bool(item.keys() & entry.keys())


def run_step(
    store: Store, leases: Leases, claims: Claims, *, only: str | None = None
) -> StepReport:
    """Sync step Claims (docs/interface.md, Sync order, step 4): renew or re-take the claims of
    items with ``cleanup.claim: held`` in an Active phase or in ``merged``, release the claims of
    ``stopped`` or ``failed`` items older than ``claim.orphan_after``, and sweep the claims of
    this store that no item holds. One item at a time, under its ticket lease.

    The listing is the only source of "this claim lapsed": when ``claims --holder`` fails or is
    incomplete the whole step does nothing (a failed read is never a lapsed claim).

    ``only`` (``sync KEY``) restricts the step to that work id: the orphan sweep, which looks at
    claims that no item holds, is not run."""
    report = StepReport()
    try:
        listing = claims.holder_claims()
    except LowerFailure as exc:
        _error(report, None, "claims_unreadable", exc.message)
        return report
    if not listing.complete:
        _error(report, None, "claims_incomplete", "ticket-queue's claim listing is incomplete")
        return report
    sql = f"SELECT {_ITEM_COLUMNS} FROM work_items WHERE cleanup_claim = 'held'"
    args: tuple[str, ...] = ()
    if only is not None:
        sql += " AND id = ?"
        args = (only,)
    for row in store.conn.execute(sql + " ORDER BY id", args).fetchall():
        _item_step(store, leases, claims, listing, _item_of(row).id, report)
    if only is None:
        _sweep(store, leases, claims, listing, report)
    return report


def _lease(leases: Leases, work_id: str, report: StepReport) -> Lease | None:
    try:
        return leases.acquire(LEASE_KIND, work_id, timeout=0.0)
    except StateError as exc:
        if exc.reason == "busy":
            report.lease_held.append(work_id)
        else:
            _error(report, work_id, exc.reason, "the ticket lease could not be taken")
        return None


def _item_step(
    store: Store,
    leases: Leases,
    claims: Claims,
    listing: Listing,
    work_id: str,
    report: StepReport,
) -> None:
    lease = _lease(leases, work_id, report)
    if lease is None:
        return
    with lease:
        item = _load_item(store, work_id)  # the state under the lease, not the earlier read
        if item is None or item.cleanup_claim != "held":
            return
        try:
            if scope.covers("claims_renew", item.phase, claim_held=True):
                if item.phase in scope.ACTIVE and _has_attention(store, item.id, "ticket_diverged"):
                    # a divergence whose release did not finish (a crash, a failed release): the
                    # claim is released, never renewed or taken again
                    _release_diverged(store, lease, claims, item, report)
                    return
                _renew_or_retake(store, lease, claims, listing, item, report)
            elif scope.covers("claims_release", item.phase, claim_held=True):
                _release_finished(store, lease, claims, item, report)
        except (LowerFailure, StateError, AttentionError, ClaimError) as exc:
            _error(report, work_id, _code(exc), sanitize_text(str(exc), limit=200))


def _release_finished(
    store: Store, lease: Lease, claims: Claims, item: _Item, report: StepReport
) -> None:
    now = durations.now()
    if item.updated is None or now - item.updated <= claims.orphan_after:
        return  # the grace period of an item with no readable ``updated`` is unknown
    result = claims.release(item.site, item.key, ReleaseMode.PLAIN, work_id=item.id)
    if not result.gone:
        _error(report, item.id, "release_failed", "the claim could not be released")
        return
    with store.transaction(lease) as conn:
        mark_released(conn, item.id)
    report.released += 1


def _renew_or_retake(
    store: Store,
    lease: Lease,
    claims: Claims,
    listing: Listing,
    item: _Item,
    report: StepReport,
) -> None:
    entry = next((e for e in listing.entries if _matches(item, e)), None)
    active = item.phase in scope.ACTIVE
    key = item.key
    if entry is not None:
        key = entry.key
        due = entry.state == "moved" or needs_renewal(entry, claims.renew_below, durations.now())
        if not due:
            _held_again(store, lease, item, _entry_claim(entry, claims.holder), active)
            return
        result = claims.claim(entry.site, key, renew=True, work_id=item.id)
        if result.held:
            _after_hold(store, lease, item, result, entry, active, report, retaken=False)
            return
        if result.status == "failed":
            _error(report, item.id, "renew_failed", "the claim could not be renewed")
            return
        if result.reason in DIVERGED_REASONS:
            _diverged(store, lease, claims, item, result.reason or "gone", active, report)
            return
        # not_held, or any other refusal: the re-take decides whether the claim is lost
    result = claims.claim(item.site, key, work_id=item.id)
    if result.held:
        _after_hold(store, lease, item, result, None, active, report, retaken=True)
    elif result.status == "refused":
        _lost(store, lease, item, result.reason or "refused", active, report)
    else:
        _error(report, item.id, "retake_failed", "the claim could not be taken again")


def _held_again(store: Store, lease: Lease, item: _Item, claim: object, active: bool) -> None:
    with store.transaction(lease) as conn:
        if claim is not None:
            store_claim(conn, item.id, claim)
        if active:
            attention_store.clear_on(conn, item.id, Trigger.CLAIM_HELD)


def _after_hold(
    store: Store,
    lease: Lease,
    item: _Item,
    result: ClaimResult,
    entry: Entry | None,
    active: bool,
    report: StepReport,
    *,
    retaken: bool,
) -> None:
    claim = result.claim or {}
    with store.transaction(lease) as conn:
        store_claim(conn, item.id, claim)
        canonical = claim.get("key")
        if isinstance(canonical, str) and canonical.upper() != item.key.upper():
            apply_moved(conn, item.id, canonical)
        if active:
            attention_store.clear_on(conn, item.id, Trigger.CLAIM_HELD)
    if not result.recovered:  # a recovered claim is held, but this call did not renew it
        (report.retaken if retaken else report.renewed).append(item.id)


def _lost(
    store: Store, lease: Lease, item: _Item, reason: str, active: bool, report: StepReport
) -> None:
    with store.transaction(lease) as conn:
        if active:
            attention_store.set_attention(
                conn, item.id, "claim_lost", reason, actor="auto:ticket-work"
            )
        else:  # merged: cleanup goes on without the claim, with no attention
            mark_released(conn, item.id)
    report.lost.append(item.id)


def _diverged(
    store: Store,
    lease: Lease,
    claims: Claims,
    item: _Item,
    reason: str,
    active: bool,
    report: StepReport,
) -> None:
    """A renewal refused with ``gone`` or ``hidden``: ``ticket_diverged`` and one plain release
    (Stale and diverged work); for a merged item only the release.

    The attention is recorded first, in its own transaction, and the release follows: a crash
    between them leaves an item that says ``ticket_diverged`` with the claim still held, which
    ``_release_diverged`` completes at the next run. The reverse order would end, after a crash,
    in a re-take that ticket-queue refuses and so in ``claim_lost``."""
    if active:
        with store.transaction(lease) as conn:
            attention_store.set_attention(
                conn, item.id, "ticket_diverged", reason, actor="auto:ticket-work"
            )
            # a claim that was lost earlier is not lost any more: the ticket diverged, and the
            # item says that alone
            attention_store.clear_attention(conn, item.id, "claim_lost")
    _release_diverged(store, lease, claims, item, report)


def _release_diverged(
    store: Store, lease: Lease, claims: Claims, item: _Item, report: StepReport
) -> None:
    """The one plain release of a diverged item, then ``cleanup.claim: released``. The claim is
    released with this store's holder only: a claim that is not ours is refused by ticket-queue and
    counts as released, so nothing of another holder is ever released."""
    released = claims.release(item.site, item.key, ReleaseMode.PLAIN, work_id=item.id)
    if not released.gone:
        _error(report, item.id, "release_failed", "the claim could not be released")
        return
    with store.transaction(lease) as conn:
        mark_released(conn, item.id)
    report.diverged.append(item.id)
    report.released += 1


def _has_attention(store: Store, work_id: str, reason: str) -> bool:
    return any(e["reason"] == reason for e in attention_store.read(store.conn, work_id))


def diverge(
    store: Store,
    lease: Lease,
    claims: Claims,
    work_id: str,
    reason: str,
    report: StepReport,
) -> bool:
    """Sync step 9 (Stale and diverged work): the ticket of an Active item with a held claim
    diverged. Records ``ticket_diverged`` (``reason`` is the claim state: ``gone``, ``reassigned``
    or ``done``), then releases the claim plainly once and sets ``cleanup.claim: released``, in
    that order. The caller holds the ticket lease. ``True`` when the item is diverged and its
    claim released; a release that failed leaves the attention and the held claim for the Claims
    step of the next run (``report.errors``)."""
    item = _load_item(store, work_id)
    if item is None or item.cleanup_claim != "held" or item.phase not in scope.ACTIVE:
        return False
    if not REASON_RE.fullmatch(reason):
        raise ClaimError("a divergence reason is not a code")
    _diverged(store, lease, claims, item, reason, True, report)
    return work_id in report.diverged


def find_entry(listing: Listing, site: str, keys: Iterable[str]) -> Entry | None:
    """The listed claim of the item with ``site`` and ``keys`` (its key and requested keys)."""
    wanted = {k.upper() for k in keys}
    return next((e for e in listing.entries if e.site == site and wanted & e.keys()), None)


def _sweep(
    store: Store, leases: Leases, claims: Claims, listing: Listing, report: StepReport
) -> None:
    """Release the claims of this store that no item holds, once older than ``orphan_after``
    (from the last renewal, else the claim time) and while their ticket lease is not held."""
    now = durations.now()
    rows = store.conn.execute(f"SELECT {_ITEM_COLUMNS} FROM work_items").fetchall()
    items = [_item_of(r) for r in rows]
    for entry in listing.entries:
        if entry.hidden or entry.holder != claims.holder:
            continue  # a hidden entry has no age; another holder's claim is never ours to release
        if any(i.cleanup_claim == "held" and _matches(i, entry) for i in items):
            continue
        since = entry.renewed_at or entry.claimed_at
        if since is None or now - since <= claims.orphan_after:
            continue
        match = next((i for i in items if _matches(i, entry)), None)
        work_id = match.id if match is not None else f"{entry.site}:{entry.key.upper()}"
        info = leases.info(LEASE_KIND, work_id)
        if info is not None and info.alive:
            report.lease_held.append(work_id)
            continue
        lease = _lease(leases, work_id, report)
        if lease is None:
            continue
        with lease:
            try:
                latest = _still_orphan(claims, entry)
                if latest is None:
                    continue  # renewed, released or unreadable since the first listing
                fresh = [_item_of(r) for r in _site_rows(store, entry.site)]
                current = next((i for i in fresh if _matches(i, latest)), None)
                if current is not None and current.cleanup_claim == "held":
                    continue  # a start stored the item after the listing: the claim is its own
                result = claims.release(latest.site, latest.key, ReleaseMode.PLAIN, work_id=work_id)
                if not result.gone:
                    _error(report, work_id, "release_failed", "the claim could not be released")
                    continue
                if current is not None:
                    with store.transaction(lease) as conn:
                        mark_released(conn, current.id)
                report.released += 1
            except (LowerFailure, StateError, ClaimError) as exc:
                _error(report, work_id, _code(exc), sanitize_text(str(exc), limit=200))


def _still_orphan(claims: Claims, entry: Entry) -> Entry | None:
    """The listing read again under the ticket lease: the claim as it is now, or ``None`` when it
    is gone, hidden, renewed within ``orphan_after`` or the listing cannot be trusted."""
    try:
        listing = claims.holder_claims()
    except LowerFailure:
        return None
    if not listing.complete:
        return None
    now = durations.now()
    for latest in listing.entries:
        if latest.site != entry.site or not (latest.keys() & entry.keys()):
            continue
        if latest.hidden or latest.holder != claims.holder:
            return None
        since = latest.renewed_at or latest.claimed_at
        if since is None or now - since <= claims.orphan_after:
            return None
        return latest
    return None
