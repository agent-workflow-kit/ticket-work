"""The ``sync`` command: the fixed step order of docs/interface.md (Sync order), one lease for the
run, per-item failure isolation and the attention set.

What this module owns (#33): the lease and its rerun, Expiry, Repair, Claims, Agents, Jobs, the
attention set (step 12) and the outbox delivery, the report and the exit code, and (#34) the
Discovery and Read steps (``discovery.py``). Stale flags (#38, ``stale.py``), Rules (#36, with
the multi-plan dialog) and Cleanup (#37, ``teardown.py``) are implemented. Linking by tier (#35)
is part of Read (``linking.py``).

Rules (#36) is ``rulestep.py``; this module gives it what the earlier steps of the pass learned
(``_ItemRun``) and prints its results in the report. Rules the code keeps:

* One run holds the sync lease for all its steps (a second ``sync`` sets ``sync_rerun`` and exits
  0; the run that finds the flag set runs its steps once more). Every per-item section takes the
  ticket lease without waiting; an item whose lease is held is skipped (``lease_held``), never
  failed, and a lease held longer than four times ``claim.orphan_after`` is shown as
  ``sync_failed`` (detail ``lease_held_long``).
* Every step runs only for the phases of the scope table (``scope.covers``).
* A failure is recorded per item (``sync_failed`` with the step and a code) and the other items
  continue. Only the loss of the sync lease or an unusable store stops the run.
* A converged store is not written again: every writer compares first.
* ``sync KEY`` restricts every step to one item, never takes the global sweeps (orphan claims,
  prompt files) and stores no cursor; ``--dry-run`` takes no lease and writes nothing.
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Final

from . import (
    adoption,
    attention,
    attention_store,
    bundle,
    discovery,
    durations,
    linking,
    outbox,
    pending,
    prompt,
    readside,
    rulestep,
    stale,
    teardown,
    workstore,
)
from . import claims as claims_module
from .adoption import AGENT_ID_RE, agent_state
from .artifact import ArtifactError, validate_artifact
from .attention import Hold, Trigger
from .claims import Outcome, decide
from .events import AgentFacts
from .exits import CallContext, Subject, map_lower
from .gateway import LowerFailure
from .jobspec import ours
from .leases import Lease
from .pending import PendingEnv
from .repair import Repair, stored_agent_id, stored_job
from .restore import JOB_ID_RE
from .sanitize import sanitize_text
from .scope import ACTIVE, TRANSIENT, covers
from .start import Failure, Services
from .startseams import RestoreRequest
from .statedir import StateError

# The meta key that holds the Unix time the last full run ended (the throttle of ``--early``).
LAST_END_KEY: Final = "last_sync_end"

# schemas/defs.json `error_code`
ERROR_CODES: Final = frozenset(
    {
        "internal",
        "invalid_argument",
        "not_found",
        "hook_vetoed",
        "lower_failed",
        "tool_missing",
        "tool_too_old",
        "partial_results",
        "repo_unresolved",
        "schema_newer",
        "refused",
        "ambiguous_key",
    }
)
# state errors that end the whole run (the sync lease is gone or the store cannot be used); every
# other state error is the failure of one item
FATAL_STATE: Final = frozenset(
    {
        "lease_lost",
        "state_io",
        "schema_newer",
        "unsafe_state_dir",
        "migration_invalid",
        "instance_mismatch",
        "no_transaction",
    }
)
# the step names of the report (`sync_error.step`)
STEP_NAMES: Final = (
    "lease",
    "expiry",
    "repair",
    "claims",
    "agents",
    "jobs",
    "discovery",
    "read",
    "stale",
    "rules",
    "cleanup",
    "hooks",
)
JOB_PHASES: Final = ("starting", "working", "in_review")
RUNNING_JOB: Final = frozenset({"queued", "starting", "running"})
TERMINAL_JOB: Final = frozenset({"failed", "canceled"})
LINK_COLUMNS: Final = frozenset({"state", "url", "repo_display", "repo_id", "facts"})
MAX_ITEM_ERRORS: Final = 64
MAX_REPORT_LIST: Final = 64
MAX_ERROR_TEXT: Final = 4096
MESSAGE_LIMIT: Final = 512


@dataclass(frozen=True)
class SyncRequest:
    key: str | None = None
    dry_run: bool = False
    yes: bool = False
    early: bool = False  # started by an event: throttled after a full run (Early trigger)


@dataclass
class SyncOutput:
    """``data`` is the sync report object. ``error`` is ``(exit code, code, message, details)``
    of the error envelope printed beside the report (exit 12, or 1 when only internal failures
    happened), else ``None``."""

    exit_code: int
    data: dict[str, Any]
    lines: list[str]
    error: tuple[int, str, str, dict[str, Any]] | None = None


@dataclass
class _ItemRun:
    errors: list[dict[str, Any]] = field(default_factory=lambda: [])
    marks: list[tuple[str, str]] = field(default_factory=lambda: [])  # (step, code) of sync_failed
    lease_held: bool = False
    lease_age_s: int | None = None
    touched: bool = False  # a step covered the item (it is in the report, its marks are judged)
    facts: AgentFacts | None = None  # the agent as read in this pass (None: not read)
    artifact_code: str = "artifact_invalid"
    job_known: bool = False  # the job was read in this pass
    job_held: str | None = None  # the hold reason of a held job
    adoption: str | None = None  # the result of Agent adoption (``adopted``, ``none``, ``unknown``)
    job_active: bool | None = None  # the job may still run (None: the job was not read)
    rules: rulestep.ItemReport | None = None  # what the Rules step did for the item
    read_ok: bool = False  # the Read step refreshed the item's pull request facts in this pass


@dataclass
class _Pass:
    only: str | None
    items: dict[str, _ItemRun] = field(default_factory=lambda: {})
    errors: list[dict[str, Any]] = field(default_factory=lambda: [])
    released: int = 0
    listing: discovery.DiscoveryState | None = None  # what Discovery read (step 7)
    discovery_failed: bool = False  # Discovery failed as a whole: the stored facts may be old
    claims_unreadable: bool = False  # the Claims step found no complete listing (and said so)
    accounts: dict[str, str | None] = field(default_factory=lambda: {})  # site -> account id

    def item(self, work_id: str) -> _ItemRun:
        return self.items.setdefault(work_id, _ItemRun())

    def error(
        self,
        work_id: str | None,
        step: str,
        code: str,
        message: str,
        *,
        mark: str | None = None,
        tool: str | None = None,
        lower_error: Mapping[str, Any] | None = None,
    ) -> None:
        """Record a failure of ``step`` (for ``work_id``, or for the run when ``None``)."""
        entry: dict[str, Any] = {
            "work_id": work_id,
            "step": step,
            "code": code if code in ERROR_CODES else "internal",
            "message": sanitize_text(message, limit=MESSAGE_LIMIT),
        }
        if tool is not None:
            entry["tool"] = tool
        if lower_error is not None:
            entry["lower_error"] = dict(lower_error)
        if len(self.errors) < MAX_ERROR_TEXT:
            self.errors.append(entry)
        if work_id is not None:
            run = self.item(work_id)
            if len(run.errors) < MAX_ITEM_ERRORS:
                run.errors.append(entry)
            run.marks.append((step, mark or str(entry["code"])))
            run.touched = True  # an item with an error is judged, whatever its phase

    def absorb(self, other: _Pass) -> None:
        """Add what ``other`` (a later pass of the same run) found: errors and counts."""
        self.released += other.released
        for entry in other.errors:
            if len(self.errors) < MAX_ERROR_TEXT:
                self.errors.append(entry)
        for work_id, theirs in other.items.items():
            mine = self.item(work_id)
            mine.errors.extend(theirs.errors[: max(0, MAX_ITEM_ERRORS - len(mine.errors))])
            mine.marks.extend(theirs.marks)
            mine.touched = mine.touched or theirs.touched
            mine.lease_held = theirs.lease_held  # the newest look at the lease
            mine.lease_age_s = theirs.lease_age_s
            if theirs.rules is not None:  # what the Rules step did in either pass
                done = mine.rules if mine.rules is not None else rulestep.ItemReport()
                mine.rules = done
                done.ran = done.ran or theirs.rules.ran
                done.events.extend(theirs.rules.events)
                done.applied.extend(theirs.rules.applied)
                done.pending.extend(theirs.rules.pending)

    def lease_held(self, work_id: str, age_s: int | None = None) -> None:
        run = self.item(work_id)
        run.lease_held = True
        run.touched = True
        if age_s is not None:
            run.lease_age_s = age_s


def _token(value: object, default: str) -> str:
    """A short code for a ``sync_failed`` detail from lower or internal text."""
    text = sanitize_text(str(value), limit=64).strip() if value is not None else ""
    return text or default


def _lower_code(code: object) -> str:
    """The error code of a sibling step's error: itself when it is a closed code, else a lower
    failure (the claim and pending steps name their own failures)."""
    if isinstance(code, str) and code in ERROR_CODES:
        return code
    if isinstance(code, str) and code in INTERNAL_CODES:
        return "internal"
    return "lower_failed"


INTERNAL_CODES: Final = frozenset(
    {"repair_failed", "state_corrupt", "state_invalid", "invalid_claim", "lease_lost", "state_io"}
)


class Sync:
    """One ``sync`` run. ``services`` supplies the store, the leases, the claims, the gateway and
    the actor (``start.new_services``)."""

    def __init__(self, services: Services, request: SyncRequest) -> None:
        self.svc = services
        self.request = request
        self._sync_lease: Lease | None = None
        self._artifact: dict[str, Any] | None = None  # the valid artifact of the agent just read

    # --- driver ---------------------------------------------------------------------------------

    def run(self) -> SyncOutput:
        store = self.svc.store
        only: str | None = None
        if self.request.key is not None:
            if store is None:
                readside.parse_typed_key(self.request.key)  # exit 2 for a value that is no key
                raise readside.not_found("work item")
            only = readside.resolve_one(store.conn, self.request.key)
        if self.request.dry_run:
            return self._dry_run(only)
        assert store is not None and self.svc.leases is not None and self.svc.claims is not None
        lease = self.svc.leases.acquire_sync()
        if lease is None:
            return self._output(_Pass(only), already_running=True, rerun=False)
        if self.request.early and self._throttled():
            # the release reads and clears ``sync_rerun``: a request that a ``sync`` made while this
            # trigger held the lease is a real request and must not be dropped with the throttle
            if not lease.release_sync():
                return self._output(_Pass(only), already_running=False, rerun=False, throttled=True)
            lease = self.svc.leases.acquire_sync()
            if lease is None:
                return self._output(_Pass(only), already_running=True, rerun=False)
        total = _Pass(only)
        rerun = False
        try:
            while True:
                self._sync_lease = lease
                ps = _Pass(only)
                self._pass(ps)
                total.absorb(ps)
                if only is None:
                    self._mark_ended(lease)
                # one transaction reads and clears the flag and gives the lease up: a request
                # cannot fall between the check and the release
                again = lease.release_sync()
                lease = None
                if not again or rerun:
                    break  # a flag set during the second pass waits for the next ``sync``
                lease = self.svc.leases.acquire_sync()
                if lease is None:
                    break  # another sync took the lease meanwhile: that run covers the work
                rerun = True
        except BaseException:
            if lease is not None:
                lease.release()
            raise
        finally:
            self._sync_lease = None
        return self._output(total, already_running=False, rerun=rerun)

    # --- the early trigger ----------------------------------------------------------------------

    def _throttled(self) -> bool:
        """Whether a full run ended less than ``sync.early_min_interval`` ago. A missing,
        unreadable or future time never throttles (a clock set back must not silence triggers)."""
        raw = self.store.meta(LAST_END_KEY)
        try:
            ended = float(raw) if raw is not None else None
        except ValueError:
            return False
        if ended is None or not math.isfinite(ended):
            return False
        interval = discovery.early_min_interval(self.svc.config.data).total_seconds()
        elapsed = durations.now().timestamp() - ended
        return 0 <= elapsed < interval

    def _mark_ended(self, lease: Lease) -> None:
        with self.store.transaction(lease) as conn:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (LAST_END_KEY, str(durations.now().timestamp())),
            )

    # --- one pass over the steps ----------------------------------------------------------------

    def _pass(self, ps: _Pass) -> None:
        self._expiry(ps)
        self._repair(ps)
        self._claims(ps)
        self._agents(ps)
        self._jobs(ps)
        self._discovery(ps)
        self._read(ps)
        self._stale(ps)
        self._rules(ps)
        self._cleanup(ps)
        self._attention(ps)
        self._hooks(ps)

    # --- helpers --------------------------------------------------------------------------------

    @property
    def store(self) -> Any:
        assert self.svc.store is not None
        return self.svc.store

    @property
    def conn(self) -> sqlite3.Connection:
        return self.store.conn

    def _rows(self, ps: _Pass) -> list[sqlite3.Row]:
        """The work items of this run, ordered by id, as they are now."""
        sql = "SELECT * FROM work_items"
        args: tuple[str, ...] = ()
        if ps.only is not None:
            sql += " WHERE id = ?"
            args = (ps.only,)
        cursor = self.conn.execute(sql + " ORDER BY id", args)
        cursor.row_factory = sqlite3.Row
        return cursor.fetchall()

    @contextmanager
    def _isolated(self, ps: _Pass, step: str, work_id: str | None) -> Iterator[None]:
        """A failure inside is the failure of ``step`` for ``work_id``: it is recorded and the
        run goes on. A lost sync lease or an unusable store ends the run."""
        try:
            yield
        except StateError as exc:
            if exc.reason in FATAL_STATE:
                raise
            ps.error(work_id, step, "internal", f"{exc.reason}: {exc}", mark=exc.reason)
        except LowerFailure as exc:
            ps.error(
                work_id,
                step,
                exc.code,
                exc.message,
                mark=_token(exc.lower_code or exc.reason or exc.code, "lower_failed"),
                tool=exc.tool,
                lower_error=exc.lower_error,
            )
        except readside.CommandError as exc:
            body = getattr(exc, "body", None)
            body = body if isinstance(body, dict) else {}
            ps.error(
                work_id,
                step,
                exc.code,
                str(exc),
                mark=_token(exc.reason or exc.code, "lower_failed"),
                tool=body.get("tool"),  # pyright: ignore[reportUnknownMemberType]
                lower_error=body.get("lower_error"),  # pyright: ignore[reportUnknownMemberType]
            )
        except (attention.AttentionError, claims_module.ClaimError) as exc:
            ps.error(
                work_id,
                step,
                "internal",
                str(exc),
                mark=_token(getattr(exc, "code", None), "internal"),
            )
        except Exception as exc:  # one item must not stop the others
            ps.error(work_id, step, "internal", f"{type(exc).__name__} in step {step}")

    @contextmanager
    def _item_lease(self, ps: _Pass, work_id: str) -> Iterator[Lease | None]:
        """The ticket lease of ``work_id``, taken without waiting; ``None`` (and the item marked
        ``lease_held``) when a live process holds it."""
        assert self.svc.leases is not None
        try:
            lease = self.svc.leases.acquire("ticket", work_id, timeout=0.0)
        except StateError as exc:
            if exc.reason != "busy":
                raise
            info = self.svc.leases.info("ticket", work_id)
            ps.lease_held(work_id, None if info is None else max(0, int(info.age_s)))
            yield None
            return
        try:
            yield lease
        finally:
            lease.release()

    def _load(self, work_id: str) -> sqlite3.Row | None:
        return workstore.load_item(self.conn, work_id)

    def _deliver(self, ps: _Pass, lease: Lease, work_id: str | None) -> None:
        try:
            outbox.deliver(self.store, self.svc.hooks, lease)
        except StateError as exc:
            if exc.reason in FATAL_STATE:
                raise
            ps.error(work_id, "hooks", "internal", f"{exc.reason}: the outbox was not delivered")

    # --- step 2: expiry -------------------------------------------------------------------------

    def _expiry(self, ps: _Pass) -> None:
        assert self.svc.leases is not None
        env = PendingEnv(
            self.store,
            self.svc.claims,
            self.svc.state_dir,
            self.svc.actor,
            tuple(self.svc.decision_ids),
            gateway=self.svc.gateway,
            restorer=self.svc.restorer,
        )
        with self._isolated(ps, "expiry", None):
            report = pending.expire_due(env, self.svc.leases, only=ps.only)
            for work_id, why in report.skipped:
                if why == "lease_held":
                    ps.lease_held(work_id)
            for pending_id, code in report.errors:
                row = self.conn.execute(
                    "SELECT work_id FROM pending WHERE id = ?", (pending_id,)
                ).fetchone()
                work_id = None if row is None else str(row[0])
                ps.error(
                    work_id, "expiry", _lower_code(code), f"a pending record: {code}", mark=code
                )
            for work_id in {w for w, _ in report.skipped}:
                ps.item(work_id).touched = True
        if ps.only is None:  # prompt files belong to no item
            with self._isolated(ps, "expiry", None):
                prompt.sweep_prompt_files(self.svc.state_dir, now=durations.now().timestamp())

    # --- step 3: repair -------------------------------------------------------------------------

    def _repair(self, ps: _Pass) -> None:
        with self._isolated(ps, "repair", None):
            report = Repair(self.svc).run(ps.only)
            for work_id in report.busy:
                ps.lease_held(work_id)
            for error in report.errors:
                work_id = error.get("work_id") or None
                ps.error(
                    work_id,
                    "repair",
                    _lower_code(error.get("code")),
                    f"{error.get('code')}: {error.get('message')}",
                    mark=error.get("code"),
                )
            # a confirmed ``launch`` record whose claim lapsed (``report.claim_lost``) is retried
            # by the next run, after the Claims step below took the claim again; one whose claim
            # is provably not ours was canceled by Repair itself

    # --- step 4: claims -------------------------------------------------------------------------

    def _claims(self, ps: _Pass) -> None:
        assert self.svc.leases is not None and self.svc.claims is not None
        with self._isolated(ps, "claims", None):
            report = claims_module.run_step(
                self.store, self.svc.leases, self.svc.claims, only=ps.only
            )
            ps.released += report.released
            for work_id in report.lease_held:
                ps.lease_held(work_id)
            for error in report.errors:
                work_id = error.get("work_id") or None
                code = error.get("code")
                if code in ("claims_unreadable", "claims_incomplete"):
                    ps.claims_unreadable = True
                ps.error(
                    work_id,
                    "claims",
                    _lower_code(code),
                    f"{code}: {error.get('message')}",
                    mark=str(code),
                )

    # --- step 5: agents -------------------------------------------------------------------------

    def _agents(self, ps: _Pass) -> None:
        for row in self._rows(ps):
            work_id = str(row["id"])
            if not covers("agents", str(row["phase"])):
                continue
            with self._isolated(ps, "agents", work_id):
                self._agent_item(ps, work_id)

    def _agent_item(self, ps: _Pass, work_id: str) -> None:
        with self._item_lease(ps, work_id) as lease:
            if lease is None:
                return
            item = self._load(work_id)
            if item is None or not covers("agents", str(item["phase"])):
                return
            ps.item(work_id).touched = True
            agent_id = stored_agent_id(item)
            if agent_id is None:
                if item["agent"] is not None:
                    raise StateError("state_corrupt", "the stored agent is not valid")
                if item["phase"] not in JOB_PHASES:
                    return  # a pending item has no job: adoption is for the phases with one
                agent_id = self._adopt(ps, item, lease)
                if agent_id is None:
                    return
                item = self._load(work_id)
                assert item is not None
            self._show_agent(ps, item, agent_id, lease)

    def _adopt(self, ps: _Pass, item: sqlite3.Row, lease: Lease) -> str | None:
        """Agent adoption for an item with no stored id. An item in ``starting`` whose job is
        still queued has no agent yet and is skipped."""
        work_id = str(item["id"])
        job = stored_job(item)
        if item["phase"] == "starting" and job.get("status") == "queued":
            return None
        found = adoption.adopt(self.svc.gateway, item)
        ps.item(work_id).adoption = "unknown" if found.ambiguous else found.result
        if found.result == "adopted" and found.agent_id is not None:
            with self.store.transaction(lease) as conn:
                workstore.update_item(
                    conn,
                    work_id,
                    agent={"id": found.agent_id, "status": "parked", "needs_attention": None},
                )
                attention_store.clear_on(conn, work_id, Trigger.AGENT_FOUND)
            return found.agent_id
        if found.ambiguous:
            with self.store.transaction(lease) as conn:
                attention_store.set_attention(
                    conn,
                    work_id,
                    "agent_missing",
                    "ambiguous",
                    actor=self.svc.actor,
                    state_dir=self.svc.state_dir,
                )
        elif found.result == "unknown":
            ps.error(
                work_id,
                "agents",
                "lower_failed",
                "agent adoption could not decide",
                mark="adoption_unknown",
            )
        return None

    def _show_agent(self, ps: _Pass, item: sqlite3.Row, agent_id: str, lease: Lease) -> None:
        """``agent-spawn show <id>``: the stored facts, the artifact of a ``done`` run and the
        phase ``working`` once a run started."""
        work_id = str(item["id"])
        result = self.svc.gateway.call("agent-spawn", ["show", agent_id, "--json"], check=False)
        outcome = map_lower(result, CallContext(subject=Subject.STORED_AGENT))
        if result.exit_code == 10:
            lower = result.failure().lower_error
            details = lower.get("details") if isinstance(lower, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            status = details.get("status") if isinstance(details, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            if status == "tearing_down":  # as `start` and `resume` read it: the job failed
                with self.store.transaction(lease) as conn:
                    attention_store.set_attention(
                        conn,
                        work_id,
                        "job_failed",
                        "tearing_down",
                        actor=self.svc.actor,
                        state_dir=self.svc.state_dir,
                    )
                ps.item(work_id).facts = AgentFacts(agent_id=agent_id, agent_missing=True)
                return
            self._agent_gone(
                ps,
                work_id,
                agent_id,
                lease,
                "torn_down" if status == "torn_down" else "unknown_agent",
            )
            return
        if not outcome.ok:
            raise Failure.from_outcome(outcome)
        data = result.data if isinstance(result.data, dict) else {}
        agent = data.get("agent")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if not isinstance(agent, dict) or agent.get("agent_id") != agent_id:  # pyright: ignore[reportUnknownMemberType]
            raise LowerFailure(
                code="lower_failed",
                message="agent-spawn printed another agent than asked",
                tool="agent-spawn",
                reason="bad_output",
            )
        if agent.get("status") == "torn_down":  # the tombstone: `show` of a torn-down full id
            self._agent_gone(ps, work_id, agent_id, lease, "torn_down")
            return
        runs = data.get("runs")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        runs = runs if isinstance(runs, list) else []
        status = agent.get("status")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        needs = agent.get("needs_attention")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        ref = _agent_ref(agent_id, status, needs)
        facts = self._agent_facts(ps, item, agent, ref, runs)
        started = _run_started(status, runs)
        with self.store.transaction(lease) as conn:
            fields: dict[str, Any] = {}
            if ref is not None and _stored_agent(item) != ref:
                fields["agent"] = ref
            if (
                facts.artifact_valid
                and item["last_artifact"] is None
                and self._artifact is not None
            ):
                fields["last_artifact"] = self._artifact
            if started and item["phase"] == "starting":
                fields["phase"] = "working"
            if fields:
                workstore.update_item(conn, work_id, **fields)
            if needs == "session_missing":  # set once: a clear first would fire the hook again
                attention_store.set_attention(
                    conn,
                    work_id,
                    "agent_missing",
                    "session_missing",
                    actor=self.svc.actor,
                    state_dir=self.svc.state_dir,
                )
            else:
                attention_store.clear_on(conn, work_id, Trigger.AGENT_FOUND)
        ps.item(work_id).facts = facts

    def _agent_gone(self, ps: _Pass, work_id: str, agent_id: str, lease: Lease, code: str) -> None:
        """The stored agent is torn down or unknown: ``agent_missing`` (the found-clear does not
        run, so the reason stays until an agent is adopted or found)."""
        with self.store.transaction(lease) as conn:
            attention_store.set_attention(
                conn,
                work_id,
                "agent_missing",
                code,
                actor=self.svc.actor,
                state_dir=self.svc.state_dir,
            )
        ps.item(work_id).facts = AgentFacts(
            agent_id=agent_id, torn_down=code == "torn_down", agent_missing=True
        )

    def _agent_facts(
        self,
        ps: _Pass,
        item: sqlite3.Row,
        agent: dict[str, Any],
        ref: dict[str, Any] | None,
        runs: list[Any],
    ) -> AgentFacts:
        status = agent.get("status")
        last = agent.get("last_outcome")
        last_outcome = last if isinstance(last, str) else None
        attention_value = ref["needs_attention"] if ref is not None else None
        run = agent.get("run")
        problem = False
        valid = item["last_artifact"] is not None
        self._artifact = None
        if not valid and last_outcome == "done":
            newest = _newest_outcome(runs)
            if newest is not None:
                try:
                    found = validate_artifact(
                        {"run": newest},
                        keys=_keys(item),
                        skill_marker=bundle.read_marker(),
                        run_token=str(item["run_token"]),
                    )
                except ArtifactError as exc:
                    problem = True
                    ps.item(str(item["id"])).artifact_code = exc.detail
                except bundle.BundleError as exc:
                    raise Failure.own(
                        12,
                        "lower_failed",
                        "the bundled plugin is unusable",
                        reason="plugin_unusable",
                        details={"cause": exc.reason},
                    ) from exc
                else:
                    valid = True
                    self._artifact = found.stored()
        return AgentFacts(
            agent_id=str(agent.get("agent_id")),
            run=str(run) if isinstance(run, int) and not isinstance(run, bool) else None,
            torn_down=status == "torn_down",
            live=status in ("live", "launching"),
            last_outcome=last_outcome,
            attention=attention_value,
            artifact_problem=problem,
            artifact_valid=valid,
        )

    # --- step 6: jobs ---------------------------------------------------------------------------

    def _jobs(self, ps: _Pass) -> None:
        for row in self._rows(ps):
            work_id = str(row["id"])
            phase = str(row["phase"])
            job = stored_job(row)
            has_ref = job.get("foreground") is True or isinstance(job.get("id"), str)
            if not covers("jobs", phase, job_ref=has_ref):
                continue
            with self._isolated(ps, "jobs", work_id):
                self._job_item(ps, work_id)

    def _job_item(self, ps: _Pass, work_id: str) -> None:
        with self._item_lease(ps, work_id) as lease:
            if lease is None:
                return
            item = self._load(work_id)
            if item is None:
                return
            job = stored_job(item)
            foreground = job.get("foreground") is True
            if item["phase"] not in JOB_PHASES or not (foreground or job.get("id")):
                return
            if not foreground and not self.svc.config.data["jobs"]["enabled"]:
                return
            ps.item(work_id).touched = True
            view = self._read_job(item, job, foreground)
            if view is None:
                return
            run = ps.item(work_id)
            run.job_known = True
            run.job_active = view.state in ("active", "held")
            run.job_held = view.hold_reason if view.state == "held" else None
            if view.status is not None and job.get("status") != view.status:
                with self.store.transaction(lease) as conn:
                    workstore.update_item(conn, work_id, job={**job, "status": view.status})
            if view.state == "terminal":
                self._job_ended(ps, item, view, lease)

    def _read_job(
        self, item: sqlite3.Row, job: dict[str, Any], foreground: bool
    ) -> _JobView | None:
        assert self.svc.leases is not None
        if foreground:
            pid, start = job.get("pid"), job.get("pid_start")
            if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
                return None  # no process to judge by: never guess
            if not isinstance(start, (str, type(None))):
                return None
            current = self.svc.leases.probe.start_of(pid)
            if current is not None and (start is None or current == start):
                return _JobView("active", "running")
            return _JobView("terminal", "failed", "foreground_dead")
        job_id = job.get("id")
        if not isinstance(job_id, str) or JOB_ID_RE.fullmatch(job_id) is None:
            raise StateError("state_corrupt", "the stored job id is malformed")
        result = self.svc.gateway.call("jobsctl", ["show", job_id, "--json"], check=False)
        if result.exit_code == 10:
            return _JobView("terminal", "failed", "job_missing")  # a pruned job
        outcome = map_lower(result, CallContext(subject=Subject.STORED_JOB))
        if not outcome.ok:
            raise Failure.from_outcome(outcome)
        data = result.data if isinstance(result.data, dict) else {}
        status = data.get("status")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if data.get("id") != job_id or not isinstance(status, str) or not ours(data):  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
            raise LowerFailure(
                code="lower_failed",
                message="jobsctl printed a job that is not this item's",
                tool="jobsctl",
                reason="bad_output",
            )
        if status in RUNNING_JOB:
            return _JobView("active", status)
        if status == "held":
            reason = data.get("hold_reason")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            return _JobView(
                "held", status, hold_reason=reason if isinstance(reason, str) else "held"
            )
        if status in TERMINAL_JOB:
            return _JobView("terminal", status, status)
        if status == "done":
            return _JobView("done", status)
        # a status that jobsctl's enum does not have (a newer jobsctl): the job may still run, so
        # it blocks ``pr_merged`` (Events: the agent condition) and is otherwise left alone
        return _JobView("active", status)

    def _job_ended(self, ps: _Pass, item: sqlite3.Row, view: _JobView, lease: Lease) -> None:
        """A terminal failed or canceled job (or a dead foreground run, or a pruned job): restore
        the start when the agent never ran, else ``job_failed``. An agent state that cannot be
        proven is not a sticky attention: ``sync_failed`` shows it and the next run decides."""
        work_id = str(item["id"])
        state = agent_state(self.svc.gateway, item, stored_agent_id(item))
        detail = view.detail or "failed"
        if state == "never_ran" and item["phase"] == "starting":
            decision = decide(Outcome.FAILURE_AFTER_WRITE, own_crash=True)
            result = self.svc.restorer.restore(
                RestoreRequest(
                    work_id=work_id,
                    cause=f"job_{detail}",
                    error={},
                    release=decision.mode,
                    actor=self.svc.actor,
                    decision_ids=tuple(self.svc.decision_ids),
                    lease=lease,
                )
            )
            if result.state == "deferred":  # nothing was undone: show it, the next run retries
                ps.error(
                    work_id,
                    "jobs",
                    "lower_failed",
                    "the restore of the start was deferred",
                    mark="restore_deferred",
                )
            self._deliver(ps, lease, work_id)
        elif state == "unknown":
            ps.error(
                work_id,
                "jobs",
                "lower_failed",
                "the agent state cannot be read",
                mark="agent_unknown",
            )
        else:
            with self.store.transaction(lease) as conn:
                attention_store.set_attention(
                    conn,
                    work_id,
                    "job_failed",
                    detail,
                    actor=self.svc.actor,
                    state_dir=self.svc.state_dir,
                )

    # --- the steps other issues own --------------------------------------------------------------

    def _report(self, ps: _Pass, step: str) -> discovery.Report:
        """The failure callback of ``discovery`` for ``step``: ``mark`` is the ``sync_failed``
        detail code, the lower code is a closed one."""

        def report(
            work_id: str | None,
            code: str,
            message: str,
            *,
            mark: str | None = None,
            tool: str | None = None,
            lower_error: Mapping[str, Any] | None = None,
        ) -> None:
            ps.error(
                work_id,
                step,
                code,
                message,
                mark=_token(mark, "lower_failed") if mark is not None else None,
                tool=tool,
                lower_error=lower_error,
            )

        return report

    def _discovery(self, ps: _Pass) -> None:
        """Step 7: ``forgectl prs`` per repository. Only a full ``sync`` stores the cursors."""
        rows = discovery.covered_rows(self._rows(ps))
        if not rows:
            return
        ps.discovery_failed = True  # until it returned: a failure that raised leaves it set
        with self._isolated(ps, "discovery", None):
            ps.listing = discovery.discover(
                config=self.svc.config.data,
                conn=self.conn,
                forge=discovery.Forge(self.svc.gateway),
                rows=rows,
                report=self._report(ps, "discovery"),
                store_cursors=None if ps.only is not None else self._store_cursors,
            )
            ps.discovery_failed = False

    def _store_cursors(self, cursors: dict[str, str]) -> None:
        assert self._sync_lease is not None
        with self.store.transaction(self._sync_lease) as conn:
            for repo, stamp in cursors.items():
                conn.execute(
                    "INSERT INTO meta(key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (discovery.CURSOR_META + repo, stamp),
                )

    def _read(self, ps: _Pass) -> None:
        """Step 8: ``forgectl show`` of the linked pull requests, the host check of the artifact
        claims and linking by tier (``linking``: ``claimed``, ``branch``, ``title``)."""
        state = ps.listing or discovery.DiscoveryState()
        forge = discovery.Forge(self.svc.gateway)
        whoami = linking.WhoAmI(self.svc.gateway)  # one answer per host and run
        for row in discovery.covered_rows(self._rows(ps)):
            work_id = str(row["id"])
            with self._isolated(ps, "read", work_id):
                self._read_item(ps, work_id, state, forge, whoami)

    def _read_item(
        self,
        ps: _Pass,
        work_id: str,
        state: discovery.DiscoveryState,
        forge: discovery.Forge,
        whoami: linking.WhoAmI,
    ) -> None:
        with self._item_lease(ps, work_id) as lease:
            if lease is None:
                return
            item = self._load(work_id)
            if item is None or not discovery.covered_rows([item]):
                return
            self._read_claims(ps, item, lease)
            reader = discovery.Reader(
                config=self.svc.config.data,
                conn=self.conn,
                forge=forge,
                state=state,
                report=self._report(ps, "read"),
            )

            def write(pr_id: str, changes: Mapping[str, Any], link: sqlite3.Row) -> None:
                changed = {k: v for k, v in changes.items() if link[k] != v}
                if not changed:
                    return
                assert set(changed) <= LINK_COLUMNS
                with self.store.transaction(lease) as conn:
                    conn.execute(
                        "UPDATE links SET "
                        + ", ".join(f"{name} = ?" for name in changed)
                        + " WHERE work_id = ? AND pr_id = ?",
                        [*changed.values(), work_id, pr_id],
                    )

            for link in reader.links(work_id):
                if not reader.due(link):
                    continue
                ps.item(work_id).touched = True
                reader.read_link(
                    work_id, link, lambda pr_id, changes, link=link: write(pr_id, changes, link)
                )
            linker = linking.Linker(
                conn=self.conn,
                transaction=lambda: self.store.transaction(lease),
                gateway=self.svc.gateway,
                forge=forge,
                whoami=whoami,
                config=self.svc.config.data,
                actor=self.svc.actor,
                decision_ids=self.svc.decision_ids,
                state_dir=self.svc.state_dir,
                report=self._report(ps, "read"),
            )
            if linker.run_item(work_id, state).changed:
                ps.item(work_id).touched = True
            ps.item(work_id).read_ok = True

    def _read_claims(self, ps: _Pass, item: sqlite3.Row, lease: Lease) -> None:
        """The host check of the artifact claims (no forgectl call)."""
        work_id = str(item["id"])
        try:
            artifact = json.loads(item["last_artifact"]) if item["last_artifact"] else None
            rejected = json.loads(item["rejected_claims"] or "[]")
        except ValueError as exc:
            raise StateError("state_corrupt", "a stored artifact claim is not valid") from exc
        if not isinstance(artifact, dict) or not isinstance(rejected, list):
            return
        outcome = discovery.reject_unmapped_claims(
            artifact,  # pyright: ignore[reportUnknownArgumentType]
            rejected,  # pyright: ignore[reportUnknownArgumentType]
            discovery.claim_hosts(self.svc.config.data, item["board"]),
        )
        if outcome is None:
            return
        ps.item(work_id).touched = True
        with self.store.transaction(lease) as conn:
            workstore.update_item(
                conn, work_id, last_artifact=outcome[0], rejected_claims=outcome[1]
            )

    def _stale(self, ps: _Pass) -> None:
        """Step 9: ``pr_idle``, ``superseded``, ``pr_closed_unmerged`` and ``ticket_diverged`` for
        the items in an Active phase (``stale``). One failing item does not stop the others."""
        if self.svc.leases is None or self.svc.claims is None:
            return
        rows = [r for r in self._rows(ps) if covers("stale_flags", str(r["phase"]))]
        ids = [str(r["id"]) for r in rows]
        if not ids:
            return
        listing: claims_module.Listing | None = None
        # one complete listing for the run, read only when a claim is held (a divergence needs
        # one): an incomplete or unreadable one judges no divergence (a missing claim is never
        # evidence). The Claims step reported that failure; reading again would report it twice.
        if not ps.claims_unreadable and any(r["cleanup_claim"] == "held" for r in rows):
            with self._isolated(ps, "stale", None):
                found = self.svc.claims.holder_claims()
                listing = found if found.complete else None
        for work_id in ids:
            with self._isolated(ps, "stale", work_id):
                self._stale_item(ps, work_id, listing)

    def _stale_item(self, ps: _Pass, work_id: str, listing: claims_module.Listing | None) -> None:
        with self._item_lease(ps, work_id) as lease:
            if lease is None:
                return
            item = self._load(work_id)
            if item is None or str(item["phase"]) not in ACTIVE:
                return
            run = ps.item(work_id)
            run.touched = True
            # the flags and the divergence fail apart: a flag that cannot be written never keeps a
            # diverged claim from being released
            with self._isolated(ps, "stale", work_id):
                self._pr_flags(ps, item, lease)
            with self._isolated(ps, "stale", work_id):
                self._diverge(ps, item, lease, listing)
            with self._isolated(ps, "stale", work_id):
                self._deliver(ps, lease, work_id)

    def _diverge(
        self,
        ps: _Pass,
        item: sqlite3.Row,
        lease: Lease,
        listing: claims_module.Listing | None,
    ) -> None:
        work_id = str(item["id"])
        reason = self._diverged_reason(ps, item, listing)
        if reason is None:
            return
        assert self.svc.claims is not None
        report = claims_module.StepReport()
        landed = claims_module.diverge(self.store, lease, self.svc.claims, work_id, reason, report)
        if landed:
            ps.released += report.released
        for error in report.errors:  # a release that failed: the Claims step finishes it
            ps.error(
                work_id,
                "stale",
                _lower_code(error.get("code")),
                f"{error.get('code')}: {error.get('message')}",
                mark=str(error.get("code")),
            )

    def _pr_flags(self, ps: _Pass, item: sqlite3.Row, lease: Lease) -> None:
        """``pr_idle``, ``pr_closed_unmerged`` and ``superseded``, level-triggered from the stored
        facts. An item whose discovery or read failed in this run keeps its flags as they are: the
        facts may be old, and a transient failure never sets or clears a flag."""
        work_id = str(item["id"])
        run = ps.item(work_id)
        if ps.discovery_failed or not run.read_ok:
            return  # the facts were not refreshed in this pass (a failed Discovery, an item the
            # Read step did not reach, say a held ticket lease): they may be old
        if any(e.get("step") in ("discovery", "read") for e in run.errors):
            return
        holds = stale.pr_holds(
            rulestep.link_rows(self.conn, work_id),
            durations.now(),
            discovery.idle_after(self.svc.config.data),
        )
        if holds is None:
            return
        with self.store.transaction(lease) as conn:
            attention_store.reconcile(
                conn, work_id, holds, actor=self.svc.actor, state_dir=self.svc.state_dir
            )

    def _diverged_reason(
        self, ps: _Pass, item: sqlite3.Row, listing: claims_module.Listing | None
    ) -> str | None:
        """Whether the ticket diverged (``stale.divergence``); only an item whose claim is held
        and that is not yet marked diverged is judged, and only from a complete listing."""
        work_id = str(item["id"])
        if listing is None or item["cleanup_claim"] != "held":
            return None
        if any(e["reason"] == "ticket_diverged" for e in attention_store.read(self.conn, work_id)):
            return None  # the Claims step finishes the release of a divergence
        try:
            requested = json.loads(item["requested_keys"] or "[]")
        except ValueError:
            requested = []
        keys = [str(item["key"]), *(k for k in requested if isinstance(k, str))]
        entry = claims_module.find_entry(listing, str(item["site"]), keys)
        if entry is None or entry.hidden or entry.state is None:
            return None
        rows = rulestep.link_rows(self.conn, work_id)
        account: str | None = None
        if entry.state == "reassigned" and item["start_assignee"] is not None:
            account = self._account(ps, str(item["site"]))
        due = False
        if entry.state == "done":
            run = ps.item(work_id)
            due = stale.rule_due(
                self.conn,
                item,
                self.svc.config.data,
                rulestep.StepInputs(run.facts, run.adoption, run.job_active),
                entry.ticket_status,
            )
        return stale.divergence(item, entry, rows, account=account, due=due)

    def _account(self, ps: _Pass, site: str) -> str | None:
        """The account id of the user on ``site`` (``ticketctl whoami``), asked once per site and
        run; a failure raises and is the failure of the item's step, so no flag is set from a
        guess (and nothing is remembered)."""
        if site in ps.accounts:
            return ps.accounts[site]
        result = self.svc.gateway.call("ticketctl", ["whoami", "--site", site, "--json"])
        data = result.require_object()
        value = data.get("account_id")
        account = value if isinstance(value, str) and value else None
        ps.accounts[site] = account
        return account

    def _rules(self, ps: _Pass) -> None:
        """Step 10: the due events of every item in an Active phase (and the retry of a merged
        item's ``pr_merged``), evaluated through ``rulestep`` (``rulewrite.RuleWriter``)."""
        if self.svc.leases is None:
            return
        ids = [
            str(r["id"])
            for r in self._rows(ps)
            if str(r["phase"]) in ACTIVE or str(r["phase"]) == "merged"
        ]
        if not ids:
            return

        def fail(
            work_id: str, code: str, message: str, mark: str, tool: str | None, lower: Any
        ) -> None:
            ps.error(
                work_id,
                "rules",
                code,
                message,
                mark=_token(mark, "lower_failed"),
                tool=tool,
                lower_error=lower,
            )

        def inputs(work_id: str) -> rulestep.StepInputs:
            run = ps.item(work_id)
            return rulestep.StepInputs(run.facts, run.adoption, run.job_active)

        def report(work_id: str) -> rulestep.ItemReport:
            run = ps.item(work_id)
            run.touched = True
            if run.rules is None:
                run.rules = rulestep.ItemReport()
            return run.rules

        host = rulestep.Host(
            lease=lambda work_id: self._item_lease(ps, work_id),
            load=self._load,
            inputs=inputs,
            isolated=lambda work_id: self._isolated(ps, "rules", work_id),
            fail=fail,
            report=report,
            deliver=lambda lease, work_id: self._deliver(ps, lease, work_id),
        )
        with self._isolated(ps, "rules", None):
            rulestep.RulesStep(self.svc, host, yes=self.request.yes).run(ids)

    def _cleanup(self, ps: _Pass) -> None:
        """Step 11: the teardown of every merged item whose ``pr_merged`` rule is settled, then
        the plain claim release (``teardown.Cleanup``). A failure is the failure of one item."""
        if self.svc.leases is None or self.svc.claims is None:
            return
        ids = [str(r["id"]) for r in self._rows(ps) if covers("cleanup", str(r["phase"]))]
        if not ids:
            return

        def released() -> None:
            ps.released += 1

        host = teardown.Host(
            lease=lambda work_id: self._item_lease(ps, work_id),
            load=self._load,
            isolated=lambda work_id: self._isolated(ps, "cleanup", work_id),
            touch=lambda work_id: setattr(ps.item(work_id), "touched", True),
            released=released,
            deliver=lambda lease, work_id: self._deliver(ps, lease, work_id),
        )
        with self._isolated(ps, "cleanup", None):
            teardown.Cleanup(self.svc, host).run(ids)

    # --- step 12: attention and hooks -----------------------------------------------------------

    def _attention(self, ps: _Pass) -> None:
        for row in self._rows(ps):
            work_id = str(row["id"])
            with self._isolated(ps, "hooks", None):
                self._attention_item(ps, work_id)

    def _attention_item(self, ps: _Pass, work_id: str) -> None:
        assert self.svc.leases is not None and self.svc.claims is not None
        info = self.svc.leases.info("ticket", work_id)
        long_held = (
            info is not None
            and info.alive
            and self.svc.leases.held_too_long(info, self.svc.claims.orphan_after.total_seconds())
        )
        run = ps.items.get(work_id)
        with self._item_lease(ps, work_id) as lease:
            if lease is None:
                if long_held:
                    self._mark_long_held(work_id)
                return
            item = self._load(work_id)
            if item is None:
                return
            phase = str(item["phase"])
            holds = self._holds(item, run)
            # an item a step covered or failed for is judged, and so is one that still shows a
            # ``sync_failed`` (the step that set it may not cover the item any more): it clears
            # when this run had no error for it. Repair owns the marks of ``applying``.
            shown = any(
                e["reason"] == "sync_failed" for e in attention_store.read(self.conn, work_id)
            )
            judged = phase not in TRANSIENT and (run is not None and run.touched or shown)
            with self.store.transaction(lease) as conn:
                if holds:
                    attention_store.reconcile(
                        conn,
                        work_id,
                        holds,
                        actor=self.svc.actor,
                        state_dir=self.svc.state_dir,
                    )
                if judged:
                    if run is not None and run.marks:
                        step, code = run.marks[0]
                        attention_store.set_attention(
                            conn,
                            work_id,
                            "sync_failed",
                            {"step": step, "code": code},
                            actor=self.svc.actor,
                            state_dir=self.svc.state_dir,
                        )
                    else:
                        attention_store.clear_on(conn, work_id, Trigger.SYNC_OK)
            self._deliver(ps, lease, work_id)

    def _mark_long_held(self, work_id: str) -> None:
        """A ticket lease held longer than four times ``claim.orphan_after``: the holder is
        probably hung. The mark is written under the sync lease (the ticket lease is not ours)."""
        assert self._sync_lease is not None
        with self.store.transaction(self._sync_lease) as conn:
            attention_store.set_attention(
                conn,
                work_id,
                "sync_failed",
                {"code": "lease_held_long"},
                actor=self.svc.actor,
                state_dir=self.svc.state_dir,
            )

    def _holds(self, item: sqlite3.Row, run: _ItemRun | None) -> dict[str, Hold | None]:
        """The attention reasons derived from facts read in this pass. A reason is cleared only
        by the condition the table names (``agent_blocked``: the agent is live again or its last
        outcome is ``done``; ``job_held``: the job is not held)."""
        holds: dict[str, Hold | None] = {}
        phase = str(item["phase"])
        if run is None or phase not in ACTIVE:
            return holds
        facts = run.facts
        if facts is not None and not facts.agent_missing:
            clears = facts.live is True or facts.last_outcome == "done"
            blocked = attention.agent_blocked(facts)
            no_pr = facts.last_outcome == "done" and not self._has_pr(str(item["id"]))
            failed = attention.agent_failed(
                facts,
                phase,
                artifact_code=run.artifact_code,
                no_pr_after_done=no_pr,
            )
            if blocked is not None or clears:
                holds["agent_blocked"] = blocked
            if failed is not None or clears:
                holds["agent_failed"] = failed
        holds["candidate_link"] = linking.candidate_hold(self.conn, str(item["id"]))
        if run.job_known:
            if run.job_held is not None and item["last_report"] is None:
                existing = {
                    e["reason"]: e["detail"]
                    for e in attention_store.read(self.conn, str(item["id"]))
                }
                holds["job_held"] = Hold(
                    existing["job_held"]
                    if existing.get("job_held") is not None
                    else {"code": _token(run.job_held, "held")}
                )
            elif run.job_held is None or item["last_report"] is not None:
                holds["job_held"] = None
        return holds

    def _has_pr(self, work_id: str) -> bool:
        """Whether a pull request is linked (``linked`` or ``missing``; a candidate or an ignored
        one is none): the ``no pull request after done`` part of ``agent_failed``."""
        found = self.conn.execute(
            "SELECT 1 FROM links WHERE work_id = ? AND state IN ('linked', 'missing')", (work_id,)
        ).fetchone()
        return found is not None

    def _hooks(self, ps: _Pass) -> None:
        """The outbox rows that no per-item section delivered (Expiry and Claims write some)."""
        assert self._sync_lease is not None
        with self._isolated(ps, "hooks", None):
            outbox.deliver(self.store, self.svc.hooks, self._sync_lease)

    # --- the report -----------------------------------------------------------------------------

    def _in_report(self, row: sqlite3.Row, run: _ItemRun | None) -> bool:
        phase = str(row["phase"])
        if run is not None and (run.touched or run.errors or run.lease_held):
            return True
        return (
            phase in ACTIVE
            or phase in TRANSIENT
            or row["cleanup_claim"] == "held"
            or (phase == "merged" and row["cleanup_teardown"] in ("pending", "refused"))
        )

    def _item_entry(
        self, row: sqlite3.Row, run: _ItemRun | None, *, dry_run: bool
    ) -> dict[str, Any]:
        done = run.rules if run is not None and run.rules is not None else rulestep.ItemReport()
        entry: dict[str, Any] = {
            "id": str(row["id"]),
            "phase": str(row["phase"]),
            "events": done.events[:MAX_REPORT_LIST],
            "applied": done.applied[:MAX_REPORT_LIST],
            "pending": done.pending[:MAX_REPORT_LIST],
            "errors": list(run.errors) if run is not None else [],
            "lease_held": bool(run and run.lease_held),
        }
        if dry_run:  # the events a run would evaluate, from the stored facts alone
            entry["would_events"] = (
                rulestep.would_events(self.conn, row) if str(row["phase"]) in ACTIVE else []
            )
        if run is not None and run.lease_held:
            entry["lease_age_s"] = run.lease_age_s
        return entry

    def _output(
        self, ps: _Pass, *, already_running: bool, rerun: bool, throttled: bool = False
    ) -> SyncOutput:
        items: list[dict[str, Any]] = []
        if not already_running and not throttled and self.svc.store is not None:
            for row in self._rows(ps):
                run = ps.items.get(str(row["id"]))
                if self._in_report(row, run):
                    items.append(self._item_entry(row, run, dry_run=False))
        data: dict[str, Any] = {
            "items": items,
            "claims_released": ps.released,
            "already_running": already_running,
            "rerun": rerun,
            "partial": bool(ps.errors),
            "dry_run": False,
            "errors": ps.errors,
        }
        if self.request.early:
            data["throttled"] = throttled
        return self._finish(data, ps)

    def _dry_run(self, only: str | None) -> SyncOutput:
        ps = _Pass(only)
        items: list[dict[str, Any]] = []
        if self.svc.store is not None:
            for row in self._rows(ps):
                if self._in_report(row, None):
                    items.append(self._item_entry(row, None, dry_run=True))
        data = {
            "items": items,
            "claims_released": 0,
            "already_running": False,
            "rerun": False,
            "partial": False,
            "dry_run": True,
            "errors": [],
        }
        return self._finish(data, ps)

    def _finish(self, data: dict[str, Any], ps: _Pass) -> SyncOutput:
        lines = [
            sanitize_text(
                f"sync: {len(data['items'])} item(s), {len(data['errors'])} error(s)"
                + (" (already running)" if data["already_running"] else "")
                + (" (throttled)" if data.get("throttled") else "")
                + (" (dry run)" if data["dry_run"] else "")
            )
        ]
        for entry in data["items"]:
            held = " (ticket lease held)" if entry["lease_held"] else ""
            lines.append(sanitize_text(f"  {entry['id']}  {entry['phase']}{held}"))
        for error in data["errors"]:
            who = error["work_id"] or "-"
            lines.append(
                sanitize_text(f"  error {who} {error['step']} {error['code']}: {error['message']}")
            )
        if not ps.errors:
            return SyncOutput(0, data, lines)
        codes = {e["code"] for e in ps.errors}
        if codes == {"internal"}:
            return SyncOutput(
                1,
                data,
                lines,
                (1, "internal", "sync steps failed", {"errors": ps.errors}),
            )
        handled = any(run.touched and not run.errors for run in ps.items.values())
        code = "partial_results" if handled else "lower_failed"
        message = (
            "some sync steps failed; the other items were processed"
            if handled
            else "sync could not reach a lower tool"
        )
        return SyncOutput(12, data, lines, (12, code, message, {"errors": ps.errors}))


# --- stored values ------------------------------------------------------------------------------


@dataclass(frozen=True)
class _JobView:
    """What one read of the item's job says. ``state``: ``active`` (queued, starting, running, or
    a live foreground run, or a status that is not known), ``held``, ``done`` or ``terminal``
    (failed, canceled, pruned or a dead foreground run: ``detail`` names which)."""

    state: str
    status: str | None
    detail: str | None = None
    hold_reason: str | None = None


def _agent_ref(agent_id: str, status: object, needs: object) -> dict[str, Any] | None:
    if AGENT_ID_RE.fullmatch(agent_id) is None:
        return None
    if not isinstance(status, str) or not 1 <= len(status) <= 64:
        return None
    if needs is not None and not (isinstance(needs, str) and len(needs) <= 64):
        needs = None
    return {"id": agent_id, "status": status, "needs_attention": needs}


def _stored_agent(item: sqlite3.Row) -> dict[str, Any] | None:
    try:
        found = json.loads(item["agent"]) if item["agent"] else None
    except ValueError:
        return None
    return found if isinstance(found, dict) else None  # pyright: ignore[reportUnknownVariableType]


def _keys(item: sqlite3.Row) -> set[str]:
    try:
        requested = json.loads(item["requested_keys"] or "[]")
    except ValueError:
        requested = []
    names = [item["key"], *(requested if isinstance(requested, list) else [])]  # pyright: ignore[reportUnknownVariableType]
    return {str(k) for k in names if isinstance(k, str)}


def _newest_outcome(runs: list[Any]) -> dict[str, Any] | None:
    """The outcome object of the newest finished run (highest run number)."""
    best: tuple[int, dict[str, Any]] | None = None
    for entry in runs:
        if not isinstance(entry, dict):
            continue
        number = entry.get("run")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        outcome = entry.get("outcome")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if isinstance(number, int) and not isinstance(number, bool) and isinstance(outcome, dict):
            if best is None or number > best[0]:
                best = (number, outcome)  # pyright: ignore[reportUnknownVariableType]
    return None if best is None else best[1]


def _run_started(status: object, runs: list[Any]) -> bool:
    """A run started: the agent is live, or a run ended after the launch phase."""
    if status == "live":
        return True
    for entry in runs:
        outcome = entry.get("outcome") if isinstance(entry, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if isinstance(outcome, dict) and outcome.get("phase") == "session":  # pyright: ignore[reportUnknownMemberType]
            return True
    return False
