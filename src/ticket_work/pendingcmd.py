"""The ``confirm`` and ``reject`` commands (docs/interface.md, pending, confirm and reject;
Pending confirmations: the ``confirm ID`` procedure).

Both take the ticket lease of the record's work item (30 seconds, then exit 20 ``busy``) and read
the record again under it, so a concurrent ``sync`` expiry, ``reject``, ``confirm`` or ``start``
decides first or second, never in between. ``confirm`` of a ``start`` record re-runs the start
order's read side (``Start.evaluate``) against live data, renews the claim, runs the other
``pre-`` hooks, compares the plan hashes and the launch summary hash, asks (or takes ``--yes``) and
hands over to ``Start.apply`` (steps 9 to 12), which marks the record ``confirmed`` in the step-9
transaction. The starter's ``unattended`` flag and actor come from the record
(``start.PendingOrigin``), the writes carry the confirmer's actor.

``confirm`` of a ``transition`` or ``comment`` record (the ``stopped`` rule of ``stop``, and later
the rules of ``sync``) re-evaluates the rule write through ``rulewrite``; a ``launch`` record is the
job's (#30). ``reject`` of a ``transition`` or ``comment`` record only closes it (and marks its
event ``declined``).
"""

from __future__ import annotations

import dataclasses
import json
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from . import attention_store, durations, launchpending, outbox, workstore
from .audit import Attempt
from .claims import ClaimError, store_claim
from .job import parse_snapshot
from .leases import Lease
from .pending import PendingEnv, drop_record, end_start, expire_record, is_past
from .readside import pending_record
from .rulewrite import RuleWriter
from .sanitize import sanitize_text
from .scope import ACTIVE
from .start import (
    Candidate,
    Failure,
    PendingOrigin,
    Prepared,
    Services,
    Start,
    StartOutput,
    StartRequest,
    _not_implemented,  # pyright: ignore[reportPrivateUsage]
)
from .startseams import ConfirmRequest, Verdict, matrix_row
from .statedir import StateError
from .ticketops import step_entries

PENDING_ID_RE = re.compile(r"pd-[a-z2-7]{8}")
LEASE_WAIT_SECONDS = 30.0
SANDBOX_LEVELS = ("off", "preferred", "required")
MODES = ("interactive", "headless")
PRE_HOOKS = ("pre-enqueue", "pre-transition")
# the live re-check refusals that end the record (docs/interface.md, confirm procedure, step 2)
PERMANENT_REASONS = frozenset(
    {"precondition_failed", "unmapped", "untrusted_reporter", "claim_lost"}
)
ESCALATION_HINT = (
    "ticketctl escalated the write; complete the ticket change with ticketctl "
    "(--override-escalation), then run confirm again"
)


@dataclass(frozen=True)
class CommandArgs:
    id: str
    yes: bool = False
    dry_run: bool = False
    config_path: str | None = None


def check_id(value: str) -> str:
    if PENDING_ID_RE.fullmatch(value) is None:
        raise Failure.own(
            2, "invalid_argument", "ID is not a pending record id (pd-xxxxxxxx)", reason=None
        )
    return value


def no_such_record() -> Failure:
    return Failure.own(10, "not_found", "no such pending record")


def _refusal(reason: str, message: str, details: Mapping[str, Any] | None = None) -> Failure:
    return Failure.own(20, "refused", message, reason=reason, details=details)


def env_of(svc: Services) -> PendingEnv:
    assert svc.store is not None
    return PendingEnv(
        svc.store,
        svc.claims,
        svc.state_dir,
        svc.actor,
        tuple(svc.decision_ids),
        gateway=svc.gateway,
        restorer=svc.restorer,
    )


def renew_claim(svc: Services, lease: Lease, cand: Candidate) -> None:
    """Renew the claim of ``cand`` and re-verify it, under the ticket lease the caller holds: a
    refused renewal tries a new ``claim``, and a refusal of that is ``claim_lost`` (exit 20, the
    claim is not ours: nothing is released). The renewed claim is stored on the item."""
    claims = svc.claims
    assert claims is not None
    try:
        result = claims.claim(cand.site, cand.key, renew=True, work_id=cand.work_id)
        if not result.held:
            if result.status != "refused":
                raise Start._claim_failure(result)  # pyright: ignore[reportPrivateUsage]
            result = claims.claim(cand.site, cand.key, work_id=cand.work_id)
            if result.status == "refused":
                raise _refusal(
                    "claim_lost",
                    "the claim on the ticket cannot be taken again",
                    {"lower_reason": result.reason or "refused"},
                )
            if not result.held:
                raise Start._claim_failure(result)  # pyright: ignore[reportPrivateUsage]
    except ClaimError as exc:
        raise Failure.own(2, "invalid_argument", str(exc), reason="invalid_argument") from exc
    if result.claim is None:
        raise Start._claim_failure(result)  # pyright: ignore[reportPrivateUsage]
    cand.claim = result.claim
    assert svc.store is not None
    with svc.store.transaction(lease) as conn:
        store_claim(conn, cand.work_id, result.claim)


class _Command:
    """The part of ``confirm`` and ``reject`` they share: the record, the lease, the state."""

    def __init__(self, svc: Services, args: CommandArgs) -> None:
        self.svc = svc
        self.args = args
        self.lease: Any = None
        self.start: Start | None = None

    # --- driver ---------------------------------------------------------------------------------

    def run(self) -> StartOutput:
        try:
            output = self._run()
        except Failure as exc:
            exc.after_print = self.finish
            raise
        except BaseException:
            self._drop_lease()
            raise
        output.after_print = self.finish
        return output

    def _run(self) -> StartOutput:
        raise NotImplementedError

    def finish(self) -> None:
        """After printing: deliver the outbox rows this command wrote (a start delivers its own),
        then release the lease."""
        if self.start is not None:
            self.start._finish()  # pyright: ignore[reportPrivateUsage]
            self.lease = None  # the start released it
        try:
            if self.lease is not None and not self.args.dry_run and self.svc.store is not None:
                outbox.deliver(self.svc.store, self.svc.hooks, self.lease)
        finally:
            self._drop_lease()

    def _drop_lease(self) -> None:
        lease, self.lease = self.lease, None
        if lease is not None:
            lease.release()
        if self.start is not None:
            self.start.lease = None

    # --- the record -----------------------------------------------------------------------------

    @property
    def conn(self) -> sqlite3.Connection:
        assert self.svc.store is not None
        return self.svc.store.conn

    def _record(self) -> sqlite3.Row:
        row = workstore.load_pending(self.conn, check_id(self.args.id))
        if row is None:
            raise no_such_record()
        return row

    def open_record(self) -> tuple[sqlite3.Row, sqlite3.Row | None]:
        """The record and its item, read under the ticket lease (none for ``--dry-run``)."""
        row = self._record()
        if not self.args.dry_run:
            assert self.svc.leases is not None
            self.lease = self.svc.leases.acquire(
                "ticket", str(row["work_id"]), timeout=LEASE_WAIT_SECONDS
            )
            row = self._record()
        return row, workstore.load_item(self.conn, str(row["work_id"]))

    def check_state(self, row: sqlite3.Row) -> None:
        """Step 1, the part every action shares: the record is open and not past its expiry (an
        expired one is expired here when no ``sync`` did it, releasing its claim)."""
        if row["status"] != "open":
            raise _refusal(
                "not_pending",
                "the pending record is not open",
                {"status": str(row["status"])},
            )
        if is_past(row["expires"], row["created"], workstore.now_ts()):
            if not self.args.dry_run:
                result = expire_record(env_of(self.svc), self.lease, str(row["id"]))
                if result == "skipped_launch":  # no gateway or restorer: only a hand-built env
                    raise _not_implemented("expiring a launch confirmation", 30)
            raise _refusal(
                "expired",
                "the pending record has expired",
                {"expires": str(row["expires"] or row["created"])},
            )

    def record_object(self, pending_id: str) -> dict[str, Any]:
        row = workstore.load_pending(self.conn, pending_id)
        assert row is not None
        return pending_record(row, durations.format_ts(durations.now()))


# --- reject -------------------------------------------------------------------------------------


class Reject(_Command):
    """``reject ID``: a pending start ends with its claim released plainly and the item in phase
    ``failed`` (``restore_state: done``; a later ``start KEY`` is a restart)."""

    def _run(self) -> StartOutput:
        row, item = self.open_record()
        self.check_state(row)
        action = str(row["action"])
        released = False
        if action == "start":
            if item is None or item["phase"] != "pending":
                raise _refusal(
                    "not_pending",
                    "the item is not in phase pending",
                    {"phase": None if item is None else str(item["phase"])},
                )
            if not self.args.dry_run:
                released = end_start(env_of(self.svc), self.lease, row, status="rejected")
        elif action in ("transition", "comment"):
            if not self.args.dry_run:
                drop_record(env_of(self.svc), self.lease, row, status="rejected", extra=None)
        else:  # a launch record: cancel the held job, restore the start when the agent never ran
            if item is None or item["phase"] not in launchpending.LAUNCH_PHASES:
                raise _refusal(
                    "not_pending",
                    "the item is not in a phase a job runs in",
                    {"phase": None if item is None else str(item["phase"])},
                )
            if not self.args.dry_run:
                released = launchpending.end_launch(
                    env_of(self.svc), self.lease, row, status="rejected"
                )
        record = self.record_object(str(row["id"]))
        if self.args.dry_run:
            record = {**record, "status": "open"}
        data = {"pending": record, "work": str(row["work_id"]), "claim_released": released}
        verb = "would reject" if self.args.dry_run else "rejected"
        lines = [sanitize_text(f"{verb} {row['id']} for {row['work_id']}")]
        return StartOutput(0, data, lines)


# --- confirm ------------------------------------------------------------------------------------


class Confirm(_Command):
    def _run(self) -> StartOutput:
        row, item = self.open_record()
        self.check_state(row)
        action = str(row["action"])
        if action == "start":
            if item is None or item["phase"] != "pending":
                raise _refusal(
                    "not_pending",
                    "the item is not in phase pending",
                    {"phase": None if item is None else str(item["phase"])},
                )
            return self._confirm_start(row, item)
        if action in ("transition", "comment"):
            phase = None if item is None else str(item["phase"])
            # a record of the event ``stopped`` is the stop's: it applies to a stopped item only
            # (a restart rejects it; this guards one that was missed)
            wanted = "stopped" if row["event"] == "stopped" else None
            # the record of ``pr_merged`` outlives the phase it was made in: the item is
            # ``merged`` as soon as the event is due, and its cleanup waits for this record
            allowed = ACTIVE | {"merged"} if row["event"] == "pr_merged" else ACTIVE
            if (wanted is not None and phase != wanted) or (
                wanted is None and phase not in allowed
            ):
                raise _refusal("not_pending", "the item is not active", {"phase": phase})
            assert item is not None
            return self._confirm_rule(row, item)
        if item is None or item["phase"] not in launchpending.LAUNCH_PHASES:
            raise _refusal(
                "not_pending",
                "the item is not in a phase a job runs in",
                {"phase": None if item is None else str(item["phase"])},
            )
        return self._confirm_launch(row, item)

    # --- a launch record ------------------------------------------------------------------------

    def _confirm_launch(self, row: sqlite3.Row, item: sqlite3.Row) -> StartOutput:
        """Continue a held job. No other ``pre-`` hook applies to a launch (the ``pre-launch`` hook
        that escalated is the one this record approves: the job skips it once), so the steps are
        the dialog (or ``--yes``), the claim check after a "yes" and ``jobsctl retry``."""
        svc = self.svc
        work_id = str(row["work_id"])
        if self.args.dry_run:
            lines = [sanitize_text(f"would confirm {row['id']} for {work_id}")]
            return self._output(row, None, [], None, 0, lines, keep_open=True)
        svc.decision_ids = self._decision_ids(row)
        start = Start(
            svc,
            StartRequest(
                key=work_id.partition(":")[2], yes=self.args.yes, config_path=self.args.config_path
            ),
        )
        start.lease = self.lease
        self.start = start
        settings = parse_snapshot(item["settings"])
        request = ConfirmRequest(
            work_id=work_id,
            key=str(item["key"]),
            title=str(item["title"] or ""),
            actor=svc.actor,
            human=svc.human,
            tty=svc.tty,
            yes=self.args.yes,
            rule_confirm="ask",
            gate_allows=False,
            empty_plan=False,
            queue_full=False,
            repo=str(item["repo"]),
            branch=str(item["branch"]),
            base=str(item["base"]),
            mode=settings.mode,
            sandbox=settings.sandbox,
            setting_sources=list(settings.setting_sources),
            reporter_account_id=None,
            reporter_display_name=None,
            reporter_trusted=False,
        )
        verdict = svc.confirmation.decide(request)
        if verdict is Verdict.PENDING:
            raise Failure.own(
                2,
                "invalid_argument",
                "confirm needs a terminal to ask on, or --yes with a human actor",
                reason="human_only",
            )
        if verdict is Verdict.DECLINED:
            raise Failure.own(20, "refused", "the confirmation was declined", reason="declined")
        if matrix_row(request) == 7:  # the dialog said yes and held the lease for a while
            cand = Candidate(
                site=str(item["site"]),
                key=str(item["key"]),
                work_id=work_id,
                claim=None,
                renewed=None,
                item=item,
                restart=False,
            )
            try:
                self._renew_claim(start, cand)
            except Failure as exc:
                if exc.reason == "claim_lost":  # the claim is not ours: nothing is released
                    launchpending.reject_lost_claim(env_of(svc), self.lease, row, item)
                raise
        job = launchpending.retry_held_job(env_of(svc), self.lease, row, item)
        lines = [f"confirmed {row['id']} for {work_id}"]
        return self._output(row, None, [], job, 0, lines)

    # --- a transition or comment record ---------------------------------------------------------

    def _confirm_rule(self, row: sqlite3.Row, item: sqlite3.Row) -> StartOutput:
        """Steps 1 and 3 to 6 for a status-map rule write (``rulewrite``): re-plan, compare, ask,
        renew the claim after a dialog yes (a held claim only: an item that was stopped holds
        none), apply. A rule that is gone or turned off, a ``from`` that no longer matches, a
        diverged ticket (the attention ``ticket_diverged``) and a lost claim reject the record
        (``details.rejected_by: confirm_recheck``) and apply nothing;
        a lost claim is not released."""
        svc = self.svc
        work_id = str(row["work_id"])
        if self.args.dry_run:
            lines = [sanitize_text(f"would confirm {row['id']} for {work_id}")]
            return self._output(row, None, [], None, 0, lines, keep_open=True)
        if any(e["reason"] == "ticket_diverged" for e in attention_store.read(self.conn, work_id)):
            # the ticket diverged while the record waited: no ticket write of the item follows
            self._reject_recheck(row, "item_diverged")
            raise _refusal(
                "precondition_failed", "the ticket of the item diverged", {"why": "item_diverged"}
            )
        if svc.claims is not None:
            svc.claims.decision_ids = list(svc.decision_ids)
        writer = RuleWriter(svc, self.lease, item)
        rule = writer.rule_of(str(row["event"]))
        if rule is None or rule.confirm == "never":
            self._reject_recheck(row, "no_rule")
            raise _refusal(
                "precondition_failed", "the rule of the event is gone", {"why": "no_rule"}
            )
        escalated = row["escalated_by"]
        skips = frozenset({escalated} if escalated in PRE_HOOKS else ())

        def renew() -> None:
            if item["cleanup_claim"] != "held":
                return
            stub = Start(svc, StartRequest(key=str(item["key"]), config_path=self.args.config_path))
            cand = Candidate(
                site=str(item["site"]),
                key=str(item["key"]),
                work_id=work_id,
                claim=None,
                renewed=None,
                item=item,
                restart=False,
            )
            try:
                self._renew_claim(stub, cand)
            except Failure as exc:
                if exc.reason == "claim_lost":  # the claim is not ours: nothing is released
                    self._reject_recheck(row, "claim_lost")
                raise

        try:
            result = writer.confirm(
                row, rule, yes=self.args.yes, before_apply=renew, escalated_skips=skips
            )
        except Failure as exc:
            current = workstore.load_pending(self.conn, str(row["id"]))
            if (
                current is not None
                and current["status"] == "open"
                and exc.exit_code == 20
                and exc.reason in PERMANENT_REASONS
            ):  # a permanent refusal of the live re-check ends the record
                self._reject_recheck(current, str(exc.reason))
            raise
        if result.failure is not None:
            raise result.failure
        if result.outcome == "skipped":  # the record was rejected by the write set
            raise _refusal(
                "precondition_failed",
                "the rule no longer applies to the ticket",
                {"why": str(result.reason)},
            )
        lines = [f"confirmed {row['id']} for {work_id}"]
        if result.outcome == "pending":
            return self._output(row, result.new_pending_id, [], None, 13, ["a new record awaits"])
        return self._output(row, None, result.applied, None, 0, lines)

    def _reject_recheck(self, row: sqlite3.Row, reason: str) -> None:
        drop_record(
            env_of(self.svc),
            self.lease,
            row,
            status="rejected",
            extra={"rejected_by": "confirm_recheck", "reason": reason},
        )

    # --- a pending start ------------------------------------------------------------------------

    def _request(self, row: sqlite3.Row) -> StartRequest:
        details = workstore.pending_details(self.conn, str(row["id"]))
        raw = details.get("overrides")
        overrides: dict[str, Any] = raw if isinstance(raw, dict) else {}  # pyright: ignore[reportUnknownVariableType]
        skill, mode, sandbox = (overrides.get(k) for k in ("skill", "mode", "sandbox"))
        if (
            (mode is not None and mode not in MODES)
            or (sandbox is not None and sandbox not in SANDBOX_LEVELS)
            or (skill is not None and not isinstance(skill, str))
        ):
            raise StateError("state_corrupt", "a stored start override is not valid")
        return StartRequest(
            key=str(row["work_id"]).partition(":")[2],
            skill=skill,
            mode=mode,
            sandbox=sandbox,
            dry_run=self.args.dry_run,
            yes=self.args.yes,
            config_path=self.args.config_path,
        )

    def _decision_ids(self, row: sqlite3.Row) -> list[str]:
        """The flags' ids and ``start-by:<starter>`` (the starter stays in the snapshot)."""
        start_by = f"start-by:{row['actor']}"
        ids = [d for d in self.svc.decision_ids if not d.startswith("start-by:")][:15]
        return [*ids, start_by]

    def _confirm_start(self, row: sqlite3.Row, item: sqlite3.Row) -> StartOutput:
        svc = self.svc
        details = workstore.pending_details(self.conn, str(row["id"]))
        ids = self._decision_ids(row)
        svc.decision_ids = ids
        if svc.claims is not None:
            svc.claims.decision_ids = list(ids)
        start = Start(svc, self._request(row))
        self.start = start
        start._check_request()  # pyright: ignore[reportPrivateUsage]
        unattended = details.get("unattended")
        restart = details.get("restart", False)
        if not isinstance(unattended, bool) or not isinstance(restart, bool):
            raise StateError("state_corrupt", "a stored start record has a malformed detail")
        start.origin = PendingOrigin(
            actor=str(row["actor"]),
            unattended=unattended,
            hint=ESCALATION_HINT,
        )
        escalated = row["escalated_by"]
        start.skip_hooks = frozenset({escalated} if escalated in PRE_HOOKS else ())
        start.lease = self.lease
        cand = Candidate(
            site=str(item["site"]),
            key=str(item["key"]),
            work_id=str(item["id"]),
            claim=None,
            renewed=None,
            item=item,
            restart=restart,
        )
        try:
            prep = start.evaluate(cand)
            if not self.args.dry_run:
                self._renew_claim(start, cand)
        except Failure as exc:
            self._recheck_failed(row, exc)
            raise
        if self.args.dry_run:
            return self._dry_run(row, prep)
        blocking, gate = start.run_hooks(prep)
        if blocking is not None and blocking.verdict == "veto":
            raise start._veto(blocking)  # pyright: ignore[reportPrivateUsage]
        if blocking is not None:
            # an escalation leaves the record, the item and the claim as they are
            return self._output(row, None, [], None, 13, ["escalated again"])
        if self._stale(row, prep):
            return self._superseded(row, prep, start)
        req = dataclasses.replace(
            start._confirm_request(prep, gate),  # pyright: ignore[reportPrivateUsage]
            rule_confirm="ask",
            gate_allows=False,
            empty_plan=False,
        )
        # rows 5 and 8 ask nobody and end in human_only: the gate runs for the dialog (row 7) only
        stop = (
            start.gate_stop(prep.writes, req) if not prep.empty and matrix_row(req) == 7 else None
        )
        if stop is not None:
            if stop.kind == "escalate":  # the record, the item and the claim stay as they are
                return self._output(row, None, [], None, 13, ["escalated again"])
            raise start.gate_failure(stop)
        if not prep.empty:  # an empty re-plan with the same launch summary asks nothing
            verdict = svc.confirmation.decide(req)
            if verdict is Verdict.PENDING:
                raise Failure.own(
                    2,
                    "invalid_argument",
                    "confirm needs a terminal to ask on, or --yes with a human actor",
                    reason="human_only",
                )
            if verdict is Verdict.DECLINED:
                raise Failure.own(20, "refused", "the confirmation was declined", reason="declined")
            if matrix_row(req) == 7:  # the dialog said yes and held the lease for a while
                try:
                    self._renew_claim(start, cand)
                except Failure as exc:
                    # a lost claim is not ours; any other permanent reason releases plainly
                    self._recheck_failed(row, exc, release=exc.reason != "claim_lost")
                    raise
        return self._apply(row, prep, cand, start)

    def _renew_claim(self, start: Start, cand: Candidate) -> None:
        """Live re-check: the claim (see ``renew_claim``)."""
        del start
        assert self.lease is not None
        renew_claim(self.svc, self.lease, cand)

    def _recheck_failed(self, row: sqlite3.Row, failure: Failure, *, release: bool = True) -> None:
        """A permanent refusal of a live re-check (exit 20 with a reason of ``PERMANENT_REASONS``)
        rejects the record and ends the item (``failed``, claim released plainly); any other
        failure leaves everything as it is."""
        if self.args.dry_run or failure.exit_code != 20 or failure.reason not in PERMANENT_REASONS:
            return
        extra: dict[str, Any] = {"rejected_by": "confirm_recheck", "reason": failure.reason}
        end_start(
            env_of(self.svc), self.lease, row, status="rejected", extra=extra, release=release
        )

    # --- compare, apply -------------------------------------------------------------------------

    def _stale(self, row: sqlite3.Row, prep: Prepared) -> bool:
        """Steps 4 and 5: an empty re-plan with the same launch summary is fine (someone else
        applied the changes); otherwise any other hash must equal the stored one."""
        launch_same = prep.launch_sha256 == row["launch_sha256"]
        if prep.empty and launch_same:
            return False
        try:
            stored: Any = json.loads(row["plan_sha256"] or "{}")
        except ValueError as exc:
            raise StateError("state_corrupt", "the stored plan hashes are not valid") from exc
        return prep.plan_hashes != stored or not launch_same

    def _superseded(self, row: sqlite3.Row, prep: Prepared, start: Start) -> StartOutput:
        new_id = start._store_pending(  # pyright: ignore[reportPrivateUsage]
            prep, escalated_by=None, supersedes=str(row["id"])
        )
        return self._output(row, new_id, [], None, 13, ["stale_plan: a new pending record"])

    def _apply(
        self, row: sqlite3.Row, prep: Prepared, cand: Candidate, start: Start
    ) -> StartOutput:
        pending_id = str(row["id"])
        attempt = Attempt.begin(
            self.svc.state_dir,
            actor=self.svc.actor,
            decision_id=list(self.svc.decision_ids),
            target=cand.work_id,
            action="pending_confirm",
            inputs={"work_id": cand.work_id, "pending_id": pending_id},
        )
        try:
            out = start.apply(prep, cand, pending_id=pending_id)
        except Failure as exc:
            landed = "restore" in exc.body.get("details", {})
            _finish(attempt, "failed", landed)
            raise
        data = out.data
        if out.exit_code == 13 and data.get("pending") is not None:
            _finish(attempt, "ok", False)
            return self._output(
                row, str(data["pending"]["id"]), [], None, 13, ["escalated by ticketctl"]
            )
        _finish(attempt, "ok", True)
        return self._output(
            row,
            None,
            list(data["applied"]),
            data["job"],
            out.exit_code,
            [f"confirmed {pending_id} for {cand.work_id}"],
            warnings=list(data["warnings"]),
        )

    def _dry_run(self, row: sqlite3.Row, prep: Prepared) -> StartOutput:
        applied = [
            {"step": e["step"], "status": "planned"}
            for e in step_entries([w.plan for w in prep.writes])
        ]
        stale = self._stale(row, prep)
        lines = [
            sanitize_text(f"would confirm {row['id']} for {row['work_id']}"),
            *(["  the plan changed: a new pending record would be created"] if stale else []),
        ]
        return self._output(row, None, applied, None, 0, lines, keep_open=True)

    def _output(
        self,
        row: sqlite3.Row,
        new_id: str | None,
        applied: list[dict[str, Any]],
        job: dict[str, Any] | None,
        exit_code: int,
        lines: list[str],
        *,
        warnings: list[dict[str, Any]] | None = None,
        keep_open: bool = False,
    ) -> StartOutput:
        record = self.record_object(str(row["id"]))
        if keep_open:
            record = {**record, "status": "open"}
        data = {
            "pending": record,
            "work": str(row["work_id"]),
            "applied": applied,
            "job": job,
            "new_pending": self.record_object(new_id) if new_id is not None else None,
            "warnings": warnings or [],
        }
        return StartOutput(exit_code, data, [sanitize_text(line) for line in lines])


def _finish(attempt: Attempt, result: str, changed: bool) -> None:
    try:
        attempt.finish(result, changed=changed)
    except StateError:
        pass  # a failed finish is a warning: the change stands
