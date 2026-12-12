"""The sync Rules step (step 10): the due events of one work item, the status-map rules, the
phase and ``merge_wait`` that follow from them (docs/interface.md: Sync order, Status map, Events).

Events are derived from the facts the Read step *stored* and from the events already recorded, not
from a comparison with the facts before the read: an event holds while its facts hold, and it is
recorded once per event key. A crash between the read and this step, or in the middle of this
step, therefore loses nothing: the next ``sync`` derives the same events and records what is
missing. Nothing here trusts a pull request that linking did not verify: only ``linked`` links
with stored facts drive an event (``derive``).

This module owns:

* ``derive``: the facts of the links and of the agent become the pull request events and the agent
  events that hold now, the ``merge_wait`` reason and the open/merged state of the item;
* ``RulesStep``: for each item under its ticket lease, which events are due, one live read of the
  ticket, the catch-up evaluation (``statusmap.evaluate_due`` with every live pull request event,
  applied ones included), and ``rulewrite.RuleWriter`` for each write set. A human ``sync`` at a
  terminal shows every due ``confirm: ask`` plan in one dialog (``confirm.render_sync_dialog``);
* the consequences that do not depend on the rule's outcome: earlier pending records of the item
  are superseded, ``merge_wait`` and its ``post-status`` event, the phase (``working``,
  ``in_review``, ``merged``) and the attention ``rule_failed``.

The sync step supplies what it learned in this pass about the agent and the job (``StepInputs``).
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterable, Sequence
from contextlib import AbstractContextManager, ExitStack
from dataclasses import dataclass, field, replace
from typing import Any, Final

from . import attention, attention_store, linking, outbox, pending, statusmap, workstore
from .attention import Hold, Trigger
from .events import (
    PR_EVENT_ORDER,
    AgentFacts,
    ArtifactPr,
    Event,
    PrFact,
    agent_condition,
    agent_events,
    merge_wait,
    pr_events,
)
from .hook_payloads import build_payload
from .leases import Lease
from .rulewrite import SNAKE_RE, Deferred, RuleResult, RuleWriter, is_final
from .scope import ACTIVE
from .start import Failure, Services
from .startseams import Verdict

PR_STATES: Final = ("open", "closed", "merged")
# jobsctl statuses that end a job: any other status (or none) is a job that may still run
TERMINAL_JOB_STATUSES: Final = frozenset({"failed", "canceled", "succeeded", "done", "completed"})
MAX_PR_IDS: Final = 100
MERGED_FROM: Final = ("starting", "working", "in_review")
PR_ORDER: Final = {name: i for i, name in enumerate(PR_EVENT_ORDER)}


# --- what the earlier steps of the pass learned ---------------------------------------------------


@dataclass
class StepInputs:
    """The agent and the job of one item as the Agents and Jobs steps read them in this pass.

    ``agent`` is ``None`` when the agent was not read (a failed or skipped step: nothing is then
    assumed about it); ``adoption`` is the result of Agent adoption when it ran for an item with
    no stored id; ``job_active`` is ``None`` when the job was not read."""

    agent: AgentFacts | None = None
    adoption: str | None = None
    job_active: bool | None = None


@dataclass(frozen=True)
class Derived:
    """The events that hold for one item now. ``agent_known`` says that the agent condition could
    be judged in this pass (when it could not, ``pr_merged`` is never derived and ``merge_wait``
    and the phase are left as they are)."""

    pr: tuple[Event, ...] = ()
    agent: tuple[Event, ...] = ()
    merge_wait: str | None = None
    agent_known: bool = False
    open_counting: bool = False
    # every linked pull request has readable facts, there is one, and none counting is open: the
    # evidence that an item in review has no open pull request any more
    none_open: bool = False
    merged_ids: tuple[str, ...] = ()

    @property
    def merged(self) -> bool:
        return any(e.name == "pr_merged" for e in self.pr)

    @property
    def all(self) -> tuple[Event, ...]:
        return (*self.pr, *self.agent)


def _facts_of(text: object) -> dict[str, Any] | None:
    if not isinstance(text, str):
        return None
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None  # pyright: ignore[reportUnknownVariableType]


def link_rows(conn: sqlite3.Connection, work_id: str) -> list[sqlite3.Row]:
    cursor = conn.execute(
        "SELECT * FROM links WHERE work_id = ? ORDER BY created, pr_id", (work_id,)
    )
    cursor.row_factory = sqlite3.Row
    return cursor.fetchall()


def pr_facts(rows: Iterable[sqlite3.Row], base: str | None) -> list[PrFact]:
    """The facts that drive pull request events: one ``PrFact`` per ``linked`` link. A link with
    no readable stored facts is a fact that cannot be read (``unsure``: it drives nothing, since
    it might be open). A ``missing`` link is never counted (PR linking) and is left out; a
    candidate or an ignored link is no pull request of the item. ``landed`` is the landing rule
    over the stored facts (``linking.landed_ids``)."""
    linked = [r for r in rows if r["state"] == "linked"]
    merged: list[linking.MergedLink] = []
    parsed: dict[str, dict[str, Any] | None] = {}
    for row in linked:
        facts = _facts_of(row["facts"])
        parsed[str(row["pr_id"])] = facts
        if facts is None or facts.get("state") != "merged":
            continue
        head, tip, at = facts.get("head_ref"), facts.get("base_ref"), facts.get("merged_at")
        merged.append(
            linking.MergedLink(
                pr_id=str(row["pr_id"]),
                manual=row["tier"] == "manual",
                state="merged",
                counts=bool(row["counts"]),
                head_ref=head if isinstance(head, str) else None,
                base_ref=tip if isinstance(tip, str) else None,
                merged_at=at if isinstance(at, str) else None,
            )
        )
    landed = linking.landed_ids(merged, base)
    out: list[PrFact] = []
    for row in linked:
        pr_id = str(row["pr_id"])
        facts = parsed[pr_id]
        state = facts.get("state") if facts is not None else None
        if not isinstance(state, str) or state not in PR_STATES:
            out.append(PrFact(pr_id, "unknown", True, counts=True))
            continue
        draft = facts.get("draft") if facts is not None else None
        out.append(
            PrFact(
                pr_id,
                state,
                draft if isinstance(draft, bool) else True,  # an unknown draft flag is a draft
                counts=bool(row["counts"]),
                landed=pr_id in landed,
            )
        )
    return out


def artifact_prs(item: sqlite3.Row, rows: Iterable[sqlite3.Row]) -> tuple[ArtifactPr, ...]:
    """``last_artifact.prs`` joined with the links they name (by ``pr_id``)."""
    artifact = _facts_of(item["last_artifact"])
    entries: Any = artifact.get("prs") if artifact is not None else None
    if not isinstance(entries, list):
        return ()
    by_id = {str(r["pr_id"]): r for r in rows}
    out: list[ArtifactPr] = []
    for entry in entries:  # pyright: ignore[reportUnknownVariableType]
        if not isinstance(entry, dict):
            out.append(ArtifactPr("unreadable"))
            continue
        verdict = entry.get("verdict")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        pr_id = entry.get("pr_id")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        row = by_id.get(pr_id) if isinstance(pr_id, str) else None
        link_state: str | None = None
        if row is not None and row["state"] == "linked":
            facts = _facts_of(row["facts"])
            found = facts.get("state") if facts is not None else None
            link_state = found if isinstance(found, str) else None
        out.append(
            ArtifactPr(
                verdict if isinstance(verdict, str) else "unreadable",
                link_state,
                row is not None and row["state"] == "ignored",
            )
        )
    return tuple(out)


def stored_job_active(item: sqlite3.Row) -> bool:
    """Whether the stored job may still run, judged from the stored status (used when the Jobs
    step did not read it): no job is not active, an unknown status is."""
    job = _facts_of(item["job"])
    if job is None:
        return False
    if job.get("foreground") is not True and not isinstance(job.get("id"), str):
        return False
    status = job.get("status")
    return not (isinstance(status, str) and status in TERMINAL_JOB_STATUSES)


def attention_codes(conn: sqlite3.Connection, work_id: str) -> dict[str, str | None]:
    """The stored attention reasons of the item with their ``code`` detail (when it has one)."""
    out: dict[str, str | None] = {}
    for entry in attention_store.read(conn, work_id):
        detail = entry.get("detail")
        out[str(entry["reason"])] = (
            detail["code"]
            if isinstance(detail, dict) and isinstance(detail.get("code"), str)
            else None  # pyright: ignore[reportUnknownMemberType]
        )
    return out


def agent_view(
    item: sqlite3.Row,
    rows: Sequence[sqlite3.Row],
    inputs: StepInputs,
    codes: dict[str, str | None],
) -> tuple[AgentFacts | None, bool]:
    """The agent facts of the event derivation and whether the agent condition can be judged.

    A torn-down agent does not block ``pr_merged`` through the attention ``agent_missing`` it
    caused: the condition names a torn-down agent as one way to hold (Events), which the attention
    would otherwise make unreachable. Any other ``agent_missing`` (an unknown agent, a lost
    session, several candidates) blocks. An agent that was not read in this pass cannot be judged:
    nothing is assumed about it."""
    job_active = inputs.job_active if inputs.job_active is not None else stored_job_active(item)
    prs = artifact_prs(item, rows)
    agent = inputs.agent
    if agent is not None:
        missing = not agent.torn_down and (
            agent.agent_missing
            or ("agent_missing" in codes and codes["agent_missing"] != "torn_down")
        )
        return replace(agent, job_active=job_active, artifact_prs=prs, agent_missing=missing), True
    if _facts_of(item["agent"]) is None and inputs.adoption == "none":
        return AgentFacts(adoption="none", job_active=job_active), True
    return None, False


def derive(
    conn: sqlite3.Connection, item: sqlite3.Row, inputs: StepInputs, codes: dict[str, str | None]
) -> Derived:
    """The pull request and agent events that hold for ``item`` now (see the module text)."""
    rows = link_rows(conn, str(item["id"]))
    base = item["base"] if isinstance(item["base"], str) else None
    facts = pr_facts(rows, base)
    agent, known = agent_view(item, rows, inputs, codes)
    ok = known and agent is not None and agent_condition(agent)
    events = pr_events(facts, ok)
    wait = merge_wait(facts, ok) if known else None
    merged = tuple(sorted(f.pr_id for f in facts if f.state == "merged" and f.counts))
    return Derived(
        pr=events,
        agent=agent_events(inputs.agent, str(item["phase"])) if inputs.agent is not None else (),
        merge_wait=wait,
        agent_known=known,
        open_counting=any(f.counts is True and f.state == "open" for f in facts),
        none_open=bool(facts)
        and all(f.state in PR_STATES for f in facts)
        and not any(f.counts is True and f.state == "open" for f in facts),
        merged_ids=merged,
    )


def would_events(conn: sqlite3.Connection, item: sqlite3.Row) -> list[str]:
    """The names of the events a ``sync`` would evaluate for ``item`` (``--dry-run``): from the
    stored facts alone, no tool is called, so the agent is judged as not read in this pass and
    ``pr_merged`` is never listed (it needs the agent). An event that is recorded with an outcome
    that is not evaluated again is left out."""
    work_id = str(item["id"])
    derived = derive(conn, item, StepInputs(), attention_codes(conn, work_id))
    out: list[str] = []
    for event in derived.pr:
        if not is_final(_stored(conn, work_id, event)) and event.name not in out:
            out.append(event.name)
    return out


def _reason(text: str | None) -> str | None:
    """A reason as the report prints it: a snake_case word, else none (a lower tool's reason is
    passed through only when it fits the closed grammar)."""
    return text if isinstance(text, str) and SNAKE_RE.fullmatch(text) else None


def _stored(conn: sqlite3.Connection, work_id: str, event: Event) -> sqlite3.Row | None:
    row = workstore.load_event(conn, work_id, event.name, event.key)
    return None if row is None or row["outcome"] is None else row


# --- the step ------------------------------------------------------------------------------------


@dataclass
class ItemReport:
    """What the step did for one item: the report entry (``sync.json`` item) and whether the item
    was judged (a step that ran leaves ``rule_failed`` in line with the recorded events)."""

    ran: bool = False
    events: list[dict[str, Any]] = field(default_factory=lambda: [])
    applied: list[dict[str, Any]] = field(default_factory=lambda: [])
    pending: list[str] = field(default_factory=lambda: [])


@dataclass
class Host:
    """What the sync driver gives the step: the ticket lease of an item (``None`` when a live
    process holds it), the stored item, the inputs of the pass, the isolation of a failure, a
    place to report one and the delivery of the outbox rows."""

    lease: Callable[[str], AbstractContextManager[Lease | None]]
    load: Callable[[str], sqlite3.Row | None]
    inputs: Callable[[str], StepInputs]
    isolated: Callable[[str], AbstractContextManager[None]]
    fail: Callable[
        [str, str, str, str, str | None, Any], None
    ]  # id, code, message, mark, tool, lower
    report: Callable[[str], ItemReport]
    deliver: Callable[[Lease, str], None]


@dataclass
class _Eval:
    """The state of one item between its evaluation and the end of the dialog."""

    item: sqlite3.Row
    lease: Lease
    writer: RuleWriter
    derived: Derived
    report: ItemReport
    deferred: list[Deferred] = field(default_factory=lambda: [])
    # skips (caught up, no rule, never, diverged) recorded after the dialog: a no records nothing
    postponed: list[tuple[Event, Callable[[], RuleResult]]] = field(default_factory=lambda: [])
    superseding: list[str] = field(default_factory=lambda: [])  # PR events applied or pending


class RulesStep:
    """Step 10 of one ``sync`` pass."""

    def __init__(self, svc: Services, host: Host, *, yes: bool = False) -> None:
        self.svc = svc
        self.host = host
        self.yes = yes
        assert svc.store is not None
        self.store = svc.store
        self.conn = svc.store.conn

    # --- driver ---------------------------------------------------------------------------------

    def run(self, work_ids: Sequence[str]) -> None:
        """Every item of ``work_ids`` (already filtered by scope), in order. The ticket leases of
        the items that have a plan to confirm are held until the one dialog is answered."""
        with ExitStack() as held:
            waiting: list[_Eval] = []
            for work_id in work_ids:
                with self.host.isolated(work_id):
                    with ExitStack() as local:
                        lease = local.enter_context(self.host.lease(work_id))
                        if lease is None:
                            continue
                        found = self._evaluate(work_id, lease)
                        if found is not None and found.deferred:
                            held.enter_context(local.pop_all())
                            waiting.append(found)
                        elif found is not None:
                            self._finalize(found)
            if waiting:
                self._ask(waiting)

    def _ask(self, waiting: list[_Eval]) -> None:
        verdicts = self._dialog(waiting)
        for found in waiting:
            with self.host.isolated(str(found.item["id"])):
                for deferred in found.deferred:
                    verdict = verdicts[id(deferred)]
                    if verdict is Verdict.PROCEED:
                        self._record(found, deferred.event, found.writer.finish(deferred))
                    elif verdict is Verdict.PENDING:
                        self._record(found, deferred.event, found.writer.to_pending(deferred))
                    else:  # a no records nothing: the events stay due
                        found.writer.abandon(deferred)
                if any(verdicts[id(d)] is not Verdict.DECLINED for d in found.deferred):
                    self._flush(found)
                found.deferred.clear()
                found.postponed.clear()
                self._finalize(found)

    def _dialog(self, waiting: Sequence[_Eval]) -> dict[int, Verdict]:
        """One dialog for every plan that needs a person (the multi-plan dialog of ``sync``): the
        verdict of each deferred plan by identity. A policy without the multi-plan dialog is asked
        plan by plan."""
        deferred = [d for found in waiting for d in found.deferred]
        policy: Any = self.svc.confirmation
        ask = getattr(policy, "decide_sync", None)
        if ask is None:
            return {id(d): policy.decide(d.request) for d in deferred}
        from .confirm import SyncPlan

        views = [
            SyncPlan(
                work_id=str(found.item["id"]),
                key=str(found.item["key"]),
                title=str(found.item["title"] or ""),
                event=d.event.name,
                changes=d.changes,
            )
            for found in waiting
            for d in found.deferred
        ]
        verdict = ask(views)
        assert isinstance(verdict, Verdict)
        return {id(d): verdict for d in deferred}

    # --- one item -------------------------------------------------------------------------------

    def _evaluate(self, work_id: str, lease: Lease) -> _Eval | None:
        item = self.host.load(work_id)
        if item is None:
            return None
        phase = str(item["phase"])
        if phase not in ACTIVE and not self._merged_retry(item):
            return None
        boards = self.svc.config.data["boards"]
        name = str(item["board"] or "")
        if name not in boards:
            return None  # the board left the config: nothing can be judged
        smap = statusmap.status_map_from_config(
            name, boards[name].get("status_map") or {}, self.svc.config.data["defaults"]["confirm"]
        )
        codes = attention_codes(self.conn, work_id)
        if phase in ACTIVE:
            derived = derive(self.conn, item, self.host.inputs(work_id), codes)
        else:  # a merged item: the stored ``pr_merged`` events that wait for a retry
            derived = Derived(pr=self._merged_events(work_id))
        report = self.host.report(work_id)
        report.ran = True
        writer = RuleWriter(self.svc, lease, item)
        writer.record_transient = False
        found = _Eval(item, lease, writer, derived, report)
        events = derived.all
        due = [e for e in events if not is_final(_stored(self.conn, work_id, e))]
        diverged = "ticket_diverged" in codes
        live: str | None = None
        if due and not diverged and any(smap.active(e.name) is not None for e in due):
            try:
                live = writer.live_status()
            except Failure as exc:  # transient: the events stay due
                self._fail(work_id, exc)
                return found
        pr_live = tuple(e for e in events if e.name in PR_ORDER)
        chain: list[statusmap.Rule] = []
        due_ids = {e.ident for e in due}
        for decision in statusmap.evaluate_due(smap, pr_live, live):
            event = decision.event
            if event.ident not in due_ids:
                if decision.skip_reason == "caught_up" and decision.rule is not None:
                    chain.append(decision.rule)
                continue
            self._one(found, smap, event, decision, tuple(chain), live, diverged)
            if decision.skip_reason == "caught_up" and decision.rule is not None:
                chain.append(decision.rule)
        for event in events:
            if event.name not in PR_ORDER and event.ident in due_ids:
                self._one(found, smap, event, None, (), live, diverged)
        if not found.deferred:
            self._flush(found)
        return found

    def _flush(self, found: _Eval) -> None:
        """Record the skips of this evaluation (they wait for the dialog when a plan does)."""
        for event, record in found.postponed:
            self._record(found, event, record())
        found.postponed.clear()

    def _merged_events(self, work_id: str) -> tuple[Event, ...]:
        """The ``pr_merged`` events of a merged item that still wait: a reserved row (the item
        became ``merged`` before the event was evaluated, say after a transient failure) or a
        retry-on-change outcome."""
        rows = self.conn.execute(
            "SELECT event_key, outcome, reason FROM events "
            "WHERE work_id = ? AND event = 'pr_merged' ORDER BY ts, event_key",
            (work_id,),
        ).fetchall()
        return tuple(
            Event("pr_merged", str(key))
            for key, outcome, reason in rows
            if outcome is None
            or outcome == "failed"
            or (outcome == "skipped" and reason in statusmap.RETRY_SKIP_REASONS)
        )

    def _merged_retry(self, item: sqlite3.Row) -> bool:
        """A ``merged`` item whose cleanup is outstanding keeps re-evaluating a retry-on-change
        ``pr_merged`` event (Events, Teardown: cleanup gating): the gate only opens once it ends."""
        return str(item["phase"]) == "merged" and item["cleanup_teardown"] in ("pending", "refused")

    def _one(
        self,
        found: _Eval,
        smap: statusmap.StatusMap,
        event: Event,
        decision: statusmap.Evaluation | None,
        chain: tuple[statusmap.Rule, ...],
        live: str | None,
        diverged: bool,
    ) -> None:
        """One due event: record the skip the catch-up or the rule decided, or hand the rule to
        the writer."""
        work_id = str(found.item["id"])
        writer = found.writer
        rule = smap.rules.get(event.name)
        stored = _stored(self.conn, work_id, event)
        if stored is not None and not statusmap.needs_reevaluation(
            statusmap.StoredEvent(
                str(stored["outcome"]), stored["reason"], stored["rule_hash"], stored["seen_status"]
            ),
            statusmap.rule_hash(rule) if rule is not None else None,
            live,
        ):
            return  # a retry-on-change outcome whose rule and ticket status did not change
        skip: tuple[statusmap.Rule | None, str] | None = None
        if rule is not None and rule.confirm != "never" and diverged:
            skip = (rule, "item_diverged")
        elif decision is not None and decision.skip_reason == "caught_up":
            skip = (decision.rule, "caught_up")
        elif rule is None:
            skip = (None, "no_rule")
        elif rule.confirm == "never":
            skip = (rule, "never")
        if skip is not None:
            skipped, reason = skip
            found.postponed.append(
                (event, lambda: writer.record_skip(event, skipped, live, reason))
            )
            return
        assert rule is not None
        outcome = writer.begin(event, rule, yes=self.yes, live=live, caught_up=chain, defer=True)
        if isinstance(outcome, Deferred):
            found.deferred.append(outcome)
            return
        self._record(found, event, outcome)

    def _record(self, found: _Eval, event: Event, result: RuleResult) -> None:
        """What one evaluation ended as: the report entry, or the failure to plan it again."""
        work_id = str(found.item["id"])
        if result.already:
            return
        if result.outcome == "failed" and not result.permanent:
            self._applied(found, result)  # a write that landed before the failure is reported
            if result.failure is not None:
                self._fail(work_id, result.failure)
            return  # nothing was recorded: the next sync plans it again
        found.report.events.append(
            {
                "event": event.name,
                "event_key": event.key,
                "outcome": result.outcome,
                "reason": _reason(result.reason) if result.outcome != "applied" else None,
            }
        )
        self._applied(found, result)
        if result.new_pending_id is not None:
            found.report.pending.append(result.new_pending_id)
        if event.name in PR_ORDER and result.outcome in ("applied", "pending"):
            found.superseding.append(event.name)

    @staticmethod
    def _applied(found: _Eval, result: RuleResult) -> None:
        found.report.applied.extend(
            {"step": a["step"], "status": a["status"], "attempt_id": a.get("attempt_id")}
            for a in result.applied
        )

    def _fail(self, work_id: str, failure: Failure) -> None:
        body = failure.body
        lower = body.get("lower_error")
        self.host.fail(
            work_id,
            failure.code,
            str(failure),
            str(failure.reason or body.get("lower_code") or failure.code),
            body.get("tool"),
            lower if isinstance(lower, dict) else None,
        )

    # --- what follows from the events -----------------------------------------------------------

    def _finalize(self, found: _Eval) -> None:
        """Supersede earlier records, ``merge_wait``, the phase and ``rule_failed``, in one
        transaction, then deliver the outbox rows."""
        work_id = str(found.item["id"])
        item = self.host.load(work_id)
        if item is None:
            return
        with self.store.transaction(found.lease) as conn:
            for name in found.superseding:
                earlier = [n for n in PR_EVENT_ORDER if PR_ORDER[n] < PR_ORDER[name]]
                pending.supersede_earlier(conn, work_id, name, earlier)
            self._merge_wait(conn, item, found)
            self._phase(conn, item, found)
            attention_store.reconcile(
                conn,
                work_id,
                {"rule_failed": rule_failed_hold(conn, work_id, found.derived.all)},
                actor=self.svc.actor,
                state_dir=self.svc.state_dir,
            )
        self.host.deliver(found.lease, work_id)

    def _merge_wait(self, conn: sqlite3.Connection, item: sqlite3.Row, found: _Eval) -> None:
        derived = found.derived
        if not derived.agent_known or str(item["phase"]) not in ACTIVE:
            return
        wait = derived.merge_wait
        if wait == item["merge_wait"]:
            return
        work_id = str(item["id"])
        workstore.update_item(conn, work_id, merge_wait=wait)
        if wait is None:
            return
        ref = linking.work_ref(item, self.svc.actor, self.svc.decision_ids)
        outbox.enqueue(
            conn,
            "post-status",
            build_payload(
                "post-status",
                ref,
                event="pr_merged_partial",
                rule=None,
                outcome="skipped",
                reason=wait,
                pending_id=None,
                pr_ids=list(derived.merged_ids)[:MAX_PR_IDS],
            ),
            state_dir=self.svc.state_dir,
        )

    def _phase(self, conn: sqlite3.Connection, item: sqlite3.Row, found: _Eval) -> None:
        """``in_review`` while a counting pull request is open, ``working`` after, ``merged`` once
        the ``pr_merged`` condition holds (whatever the outcome of its rule)."""
        derived = found.derived
        phase = str(item["phase"])
        work_id = str(item["id"])
        target = phase
        if derived.agent_known and derived.merged and phase in MERGED_FROM:
            target = "merged"
        elif phase in ("working", "in_review") and not derived.merged:
            if derived.open_counting:
                target = "in_review"
            elif phase == "in_review" and derived.none_open:
                target = "working"  # only on evidence: facts that cannot be read demote nothing
        if target == phase:
            return
        fields: dict[str, Any] = {"phase": target}
        if target == "merged":
            for event in derived.pr:  # the event stays due while the item is no longer covered
                if event.name == "pr_merged":
                    workstore.reserve_event(conn, work_id, event.name, event.key)
            if item["cleanup_teardown"] == "not_needed" and self._teardown_wanted(item):
                fields["cleanup_teardown"] = "pending"
            attention_store.clear_on(conn, work_id, Trigger.MERGED)
            attention_store.clear_on(conn, work_id, Trigger.LEFT_ACTIVE)
        workstore.update_item(conn, work_id, **fields)

    def _teardown_wanted(self, item: sqlite3.Row) -> bool:
        data = self.svc.config.data
        wanted = data.get("cleanup", {}).get("teardown", True)
        override = data.get("repos", {}).get(str(item["repo"] or ""), {})
        override = override.get("cleanup", {}) if isinstance(override, dict) else {}
        if isinstance(override, dict) and "teardown" in override:  # pyright: ignore[reportUnknownVariableType]
            wanted = override["teardown"]  # pyright: ignore[reportUnknownVariableType]
        return wanted is not False


def rule_failed_hold(conn: sqlite3.Connection, work_id: str, live: Iterable[Event]) -> Hold | None:
    """The attention ``rule_failed`` of the recorded outcomes of the events that hold now (an
    event that left the live set, say a merged set that changed, is history)."""
    recorded: dict[str, statusmap.StoredEvent] = {}
    for event in live:
        row = _stored(conn, work_id, event)
        if row is not None:
            recorded[event.name] = statusmap.StoredEvent(
                str(row["outcome"]), row["reason"], row["rule_hash"], row["seen_status"]
            )
    return attention.rule_failed(recorded)


__all__ = [
    "Derived",
    "Host",
    "ItemReport",
    "RulesStep",
    "StepInputs",
    "derive",
    "rule_failed_hold",
    "would_events",
]
