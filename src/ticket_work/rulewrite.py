"""One status-map rule write for one event (docs/interface.md: Status map, Confirmation matrix,
Apply outcomes (column "Status-map rule"), Pending confirmations).

``RuleWriter`` is used by ``stop`` (the event ``stopped``) and by ``confirm`` of a ``transition`` or
``comment`` record. The ``sync`` Rules step (#36) is the next caller: it reads the live ticket once
per item, decides the due events (``statusmap.evaluate_due``) and calls ``run`` for each one that
applies, so what an outcome means is decided here once.

The caller holds the ticket lease of the work item. Nothing here releases a claim, sets an attention
reason or changes the phase of the item: the result says what happened (``RuleResult``) and the
caller decides what that means for the item. The event row of the store (``events``) is written
in the same transaction as the ``post-status`` hook row.

Rule writes are the transition (with ``--assign me`` and ``--resolution`` when the rule has them)
and, when the rule has ``comment: true``, one comment. They form one write set: one hook round, one
decision of the Confirmation matrix, one pending record (action ``transition``, or ``comment`` when
only the comment is due).
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from . import durations, outbox, prompt, statusmap, workstore
from .audit import Attempt
from .events import Event
from .exits import CallContext, Subject, map_lower
from .gateway import LowerFailure, LowerResult
from .hook_payloads import WorkRef, build_payload
from .hooks import PreResult
from .job import parse_snapshot
from .leases import Lease
from .sanitize import sanitize_text
from .start import Failure, Services, Start, Write
from .startseams import ConfirmRequest, Verdict, matrix_row
from .statedir import StateError
from .ticketops import PlanError, display_changes, first_ticket, parse_plan, status_name

# exit 12 lower reasons that end a rule write for good (Apply outcomes); a refusal (exit 20, 21,
# 22) is permanent too
PERMANENT_REASONS: Final = frozenset({"rejected", "lookup_incomplete"})
SNAKE_RE: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")
COMMENT_BODY: Final = "ticket-work ran the status-map rule of the event {event}."


@dataclass
class RuleResult:
    """What one evaluation of a rule ended as. ``outcome`` is ``applied``, ``pending``,
    ``declined``, ``skipped`` or ``failed``; ``exit_code`` is what a command that ran the rule ends
    with (0, 11, 12, 13 or 20); ``failure`` is the envelope of a ``failed`` outcome or a veto."""

    outcome: str
    exit_code: int = 0
    reason: str | None = None
    applied: list[dict[str, Any]] = field(default_factory=lambda: [])
    pending_id: str | None = None
    failure: Failure | None = None
    new_pending_id: str | None = None
    already: bool = False
    # a failed outcome that no later evaluation can change (Apply outcomes: permanent); a record
    # of a confirm that ends so is rejected, a transient one stays open
    permanent: bool = False


@dataclass
class _Set:
    """The planned write set of one evaluation."""

    live: str | None
    rule: statusmap.Rule
    writes: list[Write]

    @property
    def hashes(self) -> dict[str, str]:
        return {w.name: w.plan.sha256 for w in self.writes}


def dedupe_key(site: str, key: str, event: str, event_key: str) -> str:
    text = f"{site}:{key}:{event}:{event_key}"
    return "ticket-work:" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


def is_final(stored: sqlite3.Row | None) -> bool:
    """A stored event that is not evaluated again until it needs to be (Events)."""
    if stored is None:
        return False
    outcome = stored["outcome"]
    return outcome in ("applied", "declined", "pending") or (
        outcome == "skipped" and stored["reason"] in statusmap.FINAL_SKIP_REASONS
    )


class RuleWriter:
    def __init__(self, svc: Services, lease: Lease, item: sqlite3.Row) -> None:
        assert svc.store is not None
        self.svc = svc
        self.lease = lease
        self.item = item
        self.conn = svc.store.conn
        self.work_id = str(item["id"])
        self.site = str(item["site"])
        self.key = str(item["key"])
        self.decision_ids: list[str] = list(svc.decision_ids)
        self._body: Path | None = None
        self.phase: str = str(item["phase"])

    # --- the board's rule -----------------------------------------------------------------------

    def rule_of(self, event: str) -> statusmap.Rule | None:
        """The rule of ``event`` on the item's board, or ``None`` (none, or the board is gone)."""
        boards: Mapping[str, Any] = self.svc.config.data["boards"]
        name = str(self.item["board"] or "")
        if name not in boards:
            return None
        smap = statusmap.status_map_from_config(
            name, boards[name].get("status_map") or {}, self.svc.config.data["defaults"]["confirm"]
        )
        return smap.rules.get(event)

    # --- lower calls ----------------------------------------------------------------------------

    def _call(
        self, args: Sequence[str], *, attempt: Attempt | None = None
    ) -> tuple[LowerResult, Any]:
        try:
            result = self.svc.gateway.call("ticketctl", args, attempt=attempt, check=False)
        except LowerFailure as exc:
            raise Failure.from_lower(exc) from exc
        return result, map_lower(result, CallContext(subject=Subject.NAMED))

    def live_status(self) -> str | None:
        result, outcome = self._call(
            ["get", self.key, "--site", self.site, "--fields", "status,assignee", "--json"]
        )
        if not outcome.ok:
            raise Failure.from_outcome(outcome)
        ticket = first_ticket(result.data)
        if ticket is None:
            raise Failure.own(
                12,
                "lower_failed",
                "ticketctl printed no ticket",
                tool="ticketctl",
                details={"cause": "bad_output"},
            )
        return status_name(ticket)

    def _plan(self, rule: statusmap.Rule, live: str | None, event: Event, event_key: str) -> _Set:
        writes: list[Write] = []
        transition = ["transition", self.key, "--site", self.site, f"--to={rule.to}"]
        if rule.assign == "me":
            transition += ["--assign", "me"]
        if rule.resolution is not None:
            transition.append(f"--resolution={rule.resolution}")
        transition.append(f"--if-status={live}")
        calls: list[tuple[str, str, list[str]]] = [("transition", "transition", transition)]
        if rule.comment:
            body = self._body_file(event)
            calls.append(
                (
                    "comment",
                    "comment",
                    [
                        "comment",
                        self.key,
                        "--site",
                        self.site,
                        "--body-file",
                        str(body),
                        f"--dedupe-key={dedupe_key(self.site, self.key, event.name, event_key)}",
                    ],
                )
            )
        for name, action, args in calls:
            full = [*args, "--actor", self.svc.actor, *self._decision_args(), "--dry-run", "--json"]
            result, outcome = self._call(full)
            if not outcome.ok:
                raise Failure.from_outcome(outcome)
            try:
                plan = parse_plan(result.data, live_status=live)
            except PlanError as exc:
                raise Failure.own(
                    12,
                    "lower_failed",
                    "ticketctl printed a plan ticket-work cannot read",
                    tool="ticketctl",
                    details={"cause": "bad_output"},
                ) from exc
            if not plan.empty:
                writes.append(Write(name, action, args, plan))
        return _Set(live, rule, writes)

    def _decision_args(self) -> list[str]:
        return [f"--decision-id={d}" for d in self.decision_ids]

    def _body_file(self, event: Event) -> Path:
        if self._body is None:
            self._body = prompt.write_prompt_file(
                self.svc.state_dir, COMMENT_BODY.format(event=event.name)
            )
        return self._body

    def _cleanup(self) -> None:
        body, self._body = self._body, None
        if body is not None:
            prompt.remove_prompt_file(self.svc.state_dir, body)

    def _stored(self, event: Event) -> sqlite3.Row | None:
        """The recorded outcome of ``event``; a reserved row (no outcome yet) is none."""
        row = workstore.load_event(self.conn, self.work_id, event.name, event.key)
        return None if row is None or row["outcome"] is None else row

    @staticmethod
    def _already(stored: sqlite3.Row) -> RuleResult:
        """The result of an event that has its final outcome; a pending one names its record."""
        pending_id = stored["pending_id"] if stored["outcome"] == "pending" else None
        return RuleResult(
            str(stored["outcome"]),
            exit_code=13 if pending_id is not None else 0,
            reason=stored["reason"],
            already=True,
            pending_id=pending_id,
        )

    def skip(self, event: Event, reason: str) -> RuleResult:
        """Record an event that has no rule (``no_rule``): its hooks fire and nothing else."""
        stored = workstore.load_event(self.conn, self.work_id, event.name, event.key)
        if is_final(stored):
            assert stored is not None
            return self._already(stored)
        return self._end(event, None, None, RuleResult("skipped", reason=reason))

    # --- the evaluation (stop, and later sync) --------------------------------------------------

    def run(
        self,
        event: Event,
        rule: statusmap.Rule,
        *,
        yes: bool = False,
        skip_hooks: frozenset[str] = frozenset(),
    ) -> RuleResult:
        """Evaluate ``event`` (steps: stored outcome, live read, ``from`` guard, plans, hooks, the
        Confirmation matrix, the writes) and record its outcome."""
        stored = self._stored(event)
        rule_hash = statusmap.rule_hash(rule)
        if is_final(stored):
            assert stored is not None
            return self._already(stored)
        try:
            live = self.live_status()
            if stored is not None and not statusmap.needs_reevaluation(
                statusmap.StoredEvent(
                    str(stored["outcome"]),
                    stored["reason"],
                    stored["rule_hash"],
                    stored["seen_status"],
                ),
                rule_hash,
                live,
            ):
                return self._already(stored)
            if rule.confirm == "never":
                return self._end(event, rule, live, RuleResult("skipped", reason="never"))
            smap = statusmap.StatusMap({event.name: rule})
            decision = statusmap.evaluate_due(smap, [event], live)[0]
            if not decision.apply:
                return self._end(
                    event, rule, live, RuleResult("skipped", reason=decision.skip_reason)
                )
            planned = self._plan(rule, live, event, event.key)
            return self._decide(event, planned, yes=yes, skip_hooks=skip_hooks)
        except Failure as exc:
            return self._failed(event, rule, None, exc)
        finally:
            self._cleanup()

    def _failed(
        self, event: Event, rule: statusmap.Rule, live: str | None, failure: Failure
    ) -> RuleResult:
        reason = failure.reason or failure.body.get("lower_code") or failure.code
        result = RuleResult(
            "failed",
            exit_code=failure.exit_code,
            reason=reason if isinstance(reason, str) else None,
            failure=failure,
        )
        return self._end(event, rule, live, result)

    def _ref(self, phase: str | None = None) -> WorkRef:
        return WorkRef(
            work_id=self.work_id,
            repo=str(self.item["repo"]),
            board=str(self.item["board"]),
            site=self.site,
            key=self.key,
            phase=phase or self.phase,
            actor=self.svc.actor,
            decision_ids=self.decision_ids,
        )

    def _hooks(
        self, event: Event, planned: _Set, skip_hooks: frozenset[str]
    ) -> tuple[PreResult | None, bool]:
        """``pre-transition`` for each planned write: a veto wins over an escalation; the second
        value is the enforced-allow gate (every hook allowed)."""
        results: list[PreResult] = []
        if "pre-transition" not in skip_hooks:
            for write in planned.writes:
                result = self.svc.hooks.run_pre(
                    "pre-transition",
                    build_payload(
                        "pre-transition",
                        self._ref(),
                        event=event.name,
                        rule=event.name,
                        plan=write.plan.summary(),
                    ),
                )
                for decision_id in result.decision_ids:
                    if decision_id not in self.decision_ids and len(self.decision_ids) < 16:
                        self.decision_ids.append(decision_id)
                results.append(result)
                if result.verdict == "veto":
                    break
        for wanted in ("veto", "escalate"):
            for result in results:
                if result.verdict == wanted:
                    return result, False
        return None, bool(results) and all(r.gate_allows for r in results)

    def _request(self, planned: _Set, *, gate: bool, yes: bool) -> ConfirmRequest:
        settings = parse_snapshot(self.item["settings"])
        return ConfirmRequest(
            work_id=self.work_id,
            key=self.key,
            title=str(self.item["title"] or ""),
            actor=self.svc.actor,
            human=self.svc.human,
            tty=self.svc.tty,
            yes=yes,
            rule_confirm="auto" if planned.rule.confirm == "auto" else "ask",
            gate_allows=gate,
            empty_plan=not planned.writes,
            queue_full=False,
            repo=str(self.item["repo"] or ""),
            branch=str(self.item["branch"] or ""),
            base=str(self.item["base"] or ""),
            mode=settings.mode,
            sandbox=settings.sandbox,
            setting_sources=list(settings.setting_sources),
            reporter_account_id=None,
            reporter_display_name=None,
            reporter_trusted=False,
            changes=[c for w in planned.writes for c in display_changes(w.plan)],
        )

    def _decide(
        self, event: Event, planned: _Set, *, yes: bool, skip_hooks: frozenset[str]
    ) -> RuleResult:
        rule = planned.rule
        blocking, gate = self._hooks(event, planned, skip_hooks)
        if blocking is not None and blocking.verdict == "veto":
            outcome = blocking.vetoed_by
            assert outcome is not None
            failure = Failure.own(
                11,
                "hook_vetoed",
                f"the {outcome.hook} hook vetoed the {event.name} rule",
                details={"hook": outcome.hook},
                hook=outcome.hook,
                hook_stderr=sanitize_text(outcome.stderr, limit=4096),
                decision_ids=self.decision_ids,
            )
            return self._end(
                event,
                rule,
                planned.live,
                RuleResult("skipped", exit_code=11, reason="vetoed", failure=failure),
            )
        if blocking is not None:
            escalated = blocking.escalated_by
            assert escalated is not None
            return self._record_pending(event, planned, escalated_by=escalated.hook)
        request = self._request(planned, gate=gate, yes=yes)
        verdict = self.svc.confirmation.decide(request)
        if verdict is Verdict.DECLINED:
            return self._end(event, rule, planned.live, RuleResult("declined"))
        if verdict is Verdict.PENDING:
            return self._record_pending(event, planned, escalated_by=None)
        return self._apply(event, planned, unasked=matrix_row(request) in (3, 4))

    # --- a pending record -----------------------------------------------------------------------

    def _record_pending(
        self,
        event: Event,
        planned: _Set,
        *,
        escalated_by: str | None,
        supersedes: str | None = None,
        hint: str | None = None,
    ) -> RuleResult:
        assert self.svc.store is not None
        expiry = durations.parse_duration(self.svc.config.data["pending"]["expiry"])
        assert expiry is not None
        action = "transition" if any(w.name == "transition" for w in planned.writes) else "comment"
        details: dict[str, Any] = {
            "changes": [c for w in planned.writes for c in display_changes(w.plan)][:64],
            "writes": [w.name for w in planned.writes],
            "event_key": event.key,
            "rule_hash": statusmap.rule_hash(planned.rule),
        }
        if hint is not None:
            details["hint"] = hint
        summary = f"Apply the {event.name} rule of {self.key} (board {self.item['board']})"
        stamp = workstore.now_ts()
        with self.svc.store.transaction(self.lease) as conn:
            pending_id = workstore.insert_pending(
                conn,
                self.work_id,
                action=action,
                actor=self.svc.actor,
                summary=sanitize_text(summary, limit=1024),
                expires_in=expiry,
                plan_sha256=planned.hashes,
                launch_sha256=None,
                details=details,
                event=event.name,
                rule=event.name,
                escalated_by=escalated_by,
            )
            if supersedes is not None:
                workstore.update_pending(
                    conn,
                    supersedes,
                    status="rejected",
                    resolved=stamp,
                    details={
                        **workstore.pending_details(conn, supersedes),
                        "superseded_by": pending_id,
                    },
                )
            workstore.set_event(
                conn,
                self.work_id,
                event.name,
                event.key,
                outcome="pending",
                rule=event.name,
                rule_hash=statusmap.rule_hash(planned.rule),
                seen_status=planned.live,
                pending_id=pending_id,
                now=stamp,
            )
            expires = conn.execute(
                "SELECT expires FROM pending WHERE id = ?", (pending_id,)
            ).fetchone()[0]
            outbox.enqueue(
                conn,
                "post-pending",
                build_payload(
                    "post-pending",
                    self._ref(),
                    pending_id=pending_id,
                    action=action,
                    event=event.name,
                    summary=sanitize_text(summary, limit=1024),
                    reads_third_party=False,
                    tainted=False,
                    expires=expires,
                    dedupe_key=pending_id,
                ),
                state_dir=self.svc.state_dir,
            )
            self._status_hook(conn, event, "pending", None, pending_id)
        return RuleResult("pending", exit_code=13, pending_id=pending_id, new_pending_id=pending_id)

    # --- the writes -----------------------------------------------------------------------------

    def _apply(
        self,
        event: Event,
        planned: _Set,
        *,
        unasked: bool,
        pending_id: str | None = None,
    ) -> RuleResult:
        rule = planned.rule
        if not planned.writes:  # nothing to change: the ticket is already there
            return self._end(
                event,
                rule,
                planned.live,
                RuleResult("applied", reason="unchanged"),
                pending_id=pending_id,
            )
        applied: list[dict[str, Any]] = []
        for write in planned.writes:
            sent = self._send_retrying(event, write)
            if sent.kind == "stale":
                sent = self._replan(event, planned, write, sent, unasked=unasked)
            if sent.kind == "done":
                applied.extend(
                    {"step": kind, "status": sent.status, "attempt_id": sent.attempt_id}
                    for kind in write.plan.kinds
                )
                if write.name == "transition" and sent.status == "applied":
                    self._remember_status(rule.to)
                continue
            return self._write_failed(event, planned, sent, applied, pending_id)
        return self._end(
            event,
            rule,
            planned.live,
            RuleResult("applied", applied=applied),
            pending_id=pending_id,
        )

    def _remember_status(self, status: str) -> None:
        assert self.svc.store is not None
        with self.svc.store.transaction(self.lease) as conn:
            workstore.update_item(conn, self.work_id, last_written_status=status)

    def _replan(
        self, event: Event, planned: _Set, write: Write, sent: _Sent, *, unasked: bool
    ) -> _Sent:
        """A stale ticket: plan once more against the live ticket. A plan that is not the one that
        was confirmed is applied only when nobody was asked (``unasked``: ``confirm: auto`` or an
        enforced gate); a person confirmed one plan, not another."""
        try:
            live = self.live_status()
            # the ``from`` guard is read again against the fresh status: the ticket moved
            decision = statusmap.evaluate_due(
                statusmap.StatusMap({event.name: planned.rule}), [event], live
            )[0]
            if not decision.apply:
                return _Sent(
                    "refused",
                    failure=Failure.own(
                        20,
                        "refused",
                        "the rule no longer applies to the ticket",
                        reason="precondition_failed",
                        details={"why": decision.skip_reason},
                    ),
                    reason="precondition_failed",
                )
            fresh = self._plan(planned.rule, live, event, event.key)
        except Failure as exc:
            return _Sent("failed", failure=exc)
        again = next((w for w in fresh.writes if w.name == write.name), None)
        if again is None:
            return _Sent("done", status="unchanged")
        if again.plan.sha256 != write.plan.sha256 and not unasked:
            return _Sent("failed", failure=sent.failure, reason="stale_ticket")
        second = self._send_retrying(event, again)
        if second.kind == "stale":  # twice: transient (the next evaluation plans again)
            return _Sent("failed", failure=second.failure, reason="stale_ticket")
        return second

    def _send_retrying(self, event: Event, write: Write) -> _Sent:
        sent = self._send(event, write)
        if sent.kind == "unknown":
            sent = self._send(event, write)
            if sent.kind == "done" and sent.status == "unchanged":
                sent.status = "applied"  # the first, unanswered request is what landed
            elif sent.kind == "unknown":
                sent.kind = "failed"  # transient: the next evaluation compares again
        return sent

    def _send(self, event: Event, write: Write) -> _Sent:
        sha = write.plan.sha256
        args = [
            *write.args,
            "--yes",
            f"--expect-plan={sha}",
            "--actor",
            self.svc.actor,
            *self._decision_args(),
            "--json",
        ]
        try:
            attempt = Attempt.begin(
                self.svc.state_dir,
                actor=self.svc.actor,
                decision_id=list(self.decision_ids),
                target=self.work_id,
                action=write.action,
                inputs={
                    "work_id": self.work_id,
                    "event": event.name,
                    "rule": event.name,
                    "plan_sha256": sha,
                },
            )
        except StateError as exc:  # nothing may go out unaudited
            return _Sent(
                "failed",
                failure=Failure.own(
                    1,
                    "internal",
                    "the audit log cannot be written",
                    reason=exc.reason or "state_io",
                ),
            )
        try:
            result = self.svc.gateway.call("ticketctl", args, attempt=attempt, check=False)
        except LowerFailure as exc:
            _finish(
                attempt, "unknown" if exc.transient else "failed", None if exc.transient else False
            )
            return _Sent(
                "unknown" if exc.transient else "failed",
                attempt_id=attempt.attempt_id,
                failure=Failure.from_lower(exc),
            )
        outcome = map_lower(result, CallContext(subject=Subject.NAMED))
        data = result.data if isinstance(result.data, dict) else {}
        if outcome.ok:
            changed = data.get("result") != "unchanged"  # pyright: ignore[reportUnknownMemberType]
            _finish(attempt, "ok", changed)
            return _Sent(
                "done", attempt_id=attempt.attempt_id, status="applied" if changed else "unchanged"
            )
        lower = result.failure()
        kind = Start._classify(result, outcome, lower.lower_code, lower.reason)  # pyright: ignore[reportPrivateUsage]
        audit = {"unknown": ("unknown", None), "partial": ("partial", True)}.get(kind)
        if audit is not None:
            _finish(attempt, audit[0], audit[1])
        else:
            reason = lower.reason or lower.lower_code
            _finish(attempt, "failed", False, reason if isinstance(reason, str) else None)
        failure = (
            Failure.from_outcome(outcome)
            if outcome.error is not None
            else Failure.own(
                13, "refused", "a hook of ticketctl escalated the write", tool="ticketctl"
            )
        )
        return _Sent(
            kind,
            attempt_id=attempt.attempt_id,
            failure=failure,
            reason=lower.reason or lower.lower_code,
        )

    def _write_failed(
        self,
        event: Event,
        planned: _Set,
        sent: _Sent,
        applied: list[dict[str, Any]],
        pending_id: str | None,
    ) -> RuleResult:
        rule, live = planned.rule, planned.live
        failure = sent.failure
        if sent.kind == "escalated":  # ticketctl's own hook: a pending record, never overridden
            return self._record_pending(
                event,
                planned,
                escalated_by="ticketctl",
                supersedes=pending_id,
                hint=(
                    "ticketctl escalated the write; complete the ticket change with ticketctl "
                    "(--override-escalation), then run confirm again"
                ),
            )
        if sent.kind == "vetoed":
            return self._end(
                event,
                rule,
                live,
                RuleResult(
                    "skipped", exit_code=11, reason="vetoed", applied=applied, failure=failure
                ),
                pending_id=pending_id,
            )
        reason = sent.reason if isinstance(sent.reason, str) else None
        if sent.kind == "refused" and reason == "precondition_failed":
            return self._end(
                event,
                rule,
                live,
                RuleResult("skipped", reason="from_mismatch", applied=applied),
                pending_id=pending_id,
            )
        # a permanent refusal keeps the lower tool's exit (20, 21, 22); every other failure
        # (unknown, partial, stale twice, a transient lower failure) is exit 12 and is planned
        # again at the next evaluation
        permanent = sent.kind == "refused" or reason in PERMANENT_REASONS
        exit_code = failure.exit_code if sent.kind == "refused" and failure is not None else 12
        return self._end(
            event,
            rule,
            live,
            RuleResult(
                "failed",
                exit_code=exit_code,
                reason=reason,
                applied=applied,
                failure=failure,
                permanent=permanent,
            ),
            pending_id=pending_id,
        )

    # --- the end of an evaluation ---------------------------------------------------------------

    def _status_hook(
        self,
        conn: sqlite3.Connection,
        event: Event,
        outcome: str,
        reason: str | None,
        pending_id: str | None,
    ) -> None:
        outbox.enqueue(
            conn,
            "post-status",
            build_payload(
                "post-status",
                self._ref(),
                event=event.name,
                rule=event.name,
                outcome=outcome,
                reason=reason if reason is not None and SNAKE_RE.fullmatch(reason) else None,
                pending_id=pending_id,
                pr_ids=[],
            ),
            state_dir=self.svc.state_dir,
        )

    def _end(
        self,
        event: Event,
        rule: statusmap.Rule | None,
        live: str | None,
        result: RuleResult,
        *,
        pending_id: str | None = None,
    ) -> RuleResult:
        """Record the outcome (the event row, the ``post-status`` hook row and, for a confirmed
        record, the record) in one transaction."""
        assert self.svc.store is not None
        if pending_id is not None and result.outcome == "failed" and not result.permanent:
            return result  # transient: the record stays open (and the event pending), confirm
            # can run again
        stamp = workstore.now_ts()
        shown_reason = result.reason if result.outcome != "applied" else None
        with self.svc.store.transaction(self.lease) as conn:
            workstore.set_event(
                conn,
                self.work_id,
                event.name,
                event.key,
                outcome=result.outcome,
                reason=shown_reason,
                rule=event.name,
                rule_hash=statusmap.rule_hash(rule) if rule is not None else None,
                seen_status=live,
                pending_id=pending_id,
                now=stamp,
            )
            if pending_id is not None:
                details = workstore.pending_details(conn, pending_id)
                if result.outcome == "applied":
                    workstore.update_pending(conn, pending_id, status="confirmed", resolved=stamp)
                else:  # the rule no longer applies or was refused for good: the record ends
                    workstore.update_pending(
                        conn,
                        pending_id,
                        status="rejected",
                        resolved=stamp,
                        details={
                            **details,
                            "rejected_by": "confirm_recheck",
                            "reason": result.reason or "skipped",
                        },
                    )
            self._status_hook(conn, event, result.outcome, shown_reason, pending_id)
        return result

    # --- confirm of a stored record -------------------------------------------------------------

    def confirm(
        self,
        row: sqlite3.Row,
        rule: statusmap.Rule,
        *,
        yes: bool,
        before_apply: Callable[[], None],
        escalated_skips: frozenset[str],
    ) -> RuleResult:
        """Steps 3 to 6 of the ``confirm ID`` procedure for a ``transition`` or ``comment`` record:
        re-plan, compare the hashes with the record's, ask (or take ``--yes``), renew the claim
        through ``before_apply`` after a dialog yes, apply, and mark the record ``confirmed`` with
        the event. ``stale`` hashes make a new record and the old one ``rejected``."""
        details = workstore.pending_details(self.conn, str(row["id"]))
        event = Event(str(row["event"]), str(details.get("event_key") or "once"))
        try:
            live = self.live_status()
            decision = statusmap.evaluate_due(
                statusmap.StatusMap({event.name: rule}), [event], live
            )[0]
            if not decision.apply:
                raise Failure.own(
                    20,
                    "refused",
                    "the rule no longer applies to the ticket",
                    reason="precondition_failed",
                    details={"why": decision.skip_reason},
                )
            planned = self._plan(rule, live, event, event.key)
            try:
                stored: Any = json.loads(row["plan_sha256"] or "{}")
            except ValueError as exc:
                raise StateError("state_corrupt", "the stored plan hashes are not valid") from exc
            pending_id = str(row["id"])
            if not planned.writes:  # someone else applied it: nothing to write
                return self._apply(event, planned, unasked=False, pending_id=pending_id)
            blocking, gate = self._hooks(event, planned, escalated_skips)
            if blocking is not None and blocking.verdict == "veto":
                outcome = blocking.vetoed_by
                assert outcome is not None
                raise Failure.own(
                    11,
                    "hook_vetoed",
                    f"the {outcome.hook} hook vetoed the rule",
                    details={"hook": outcome.hook},
                    hook=outcome.hook,
                    hook_stderr=sanitize_text(outcome.stderr, limit=4096),
                    decision_ids=self.decision_ids,
                )
            if blocking is not None:
                return RuleResult("pending", exit_code=13, pending_id=pending_id)
            if planned.hashes != stored:
                return self._record_pending(
                    event, planned, escalated_by=None, supersedes=pending_id
                )
            request = self._request(planned, gate=gate, yes=yes)
            verdict = self.svc.confirmation.decide(request)
            if verdict is Verdict.PENDING:
                raise Failure.own(
                    2,
                    "invalid_argument",
                    "confirm needs a terminal to ask on, or --yes with a human actor",
                    reason="human_only",
                )
            if verdict is Verdict.DECLINED:
                raise Failure.own(20, "refused", "the confirmation was declined", reason="declined")
            if matrix_row(request) == 7:  # the dialog held the lease for a while
                before_apply()
            return self._apply(event, planned, unasked=False, pending_id=pending_id)
        finally:
            self._cleanup()


@dataclass
class _Sent:
    kind: str  # done, stale, unknown, partial, escalated, vetoed, refused, failed
    attempt_id: str | None = None
    status: str | None = None
    failure: Failure | None = None
    reason: str | None = None


def _finish(attempt: Attempt, result: str, changed: bool | None, reason: str | None = None) -> None:
    try:
        attempt.finish(result, changed=changed, reason=reason)
    except StateError:
        pass  # a failed finish is a warning: the write stands


__all__ = ["RuleResult", "RuleWriter", "dedupe_key", "is_final"]
