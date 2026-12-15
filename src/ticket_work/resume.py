"""The ``resume`` command (docs/interface.md, resume; Job command; Agent adoption).

``resume KEY`` continues the agent of an unfinished work item: it refuses unless the agent is
parked (a live agent is exit 20 ``live``), recomputes ``mode``, ``unattended`` and
``setting_sources`` of the settings snapshot from its own flags, the actor and the configuration,
takes the claim again when it lapsed, and enqueues the job that resumes the same agent (``jobsctl
retry`` for a job held with reason ``exit_13``, ``jobsctl add`` otherwise, or a foreground run
without jobsctl). It launches no agent itself: ``_job`` does, from the stored snapshot.

Order, and why:

1. Everything that can be refused is refused before anything is written: the answer file, the
   lookup, the phase, ``ticket_diverged``, an open ``launch`` record, the agent (a stored id is
   shown, otherwise adopted: ``none`` or ``unknown`` is ``not_active``), the held job, the
   foreground check (no jobsctl: a human actor only) and, for an unattended run, the live reporter
   check. Adoption never replaces a stored id.
2. The claim (a refused renewal tries a new ``claim``; a refusal of that is ``claim_lost``).
3. The job. ``retry`` of a held job stores the snapshot and the answer first (the retried job
   reads them, and a failed retry is repeated by the next ``resume``); ``add`` stores the job id,
   the snapshot, the answer and ``run_started_at`` in one transaction after the job exists (a
   crash in between leaves a job that is not the stored one: a queued one refuses itself as
   ``not_current_job`` and the next ``resume`` accepts it as it is, a held one is retried at its
   attempt; the answer of that run is lost and needs ``--prompt-file`` again).

The answer of ``--prompt-file`` is untrusted text: it is read once (at most 64 KiB, UTF-8, no NUL),
stored in ``pending_answer`` and never put in argv or an environment variable; ``_job`` fences it
(``prompt.build_prompt(answer=...)``) and clears it when the launch call returns.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Final

from . import attention_store, durations, outbox, preconditions, workstore
from .adoption import adopt
from .attention import Trigger
from .audit import Attempt
from .claims import ClaimError, store_claim
from .exits import CallContext, LowerOutcome, Subject, map_lower
from .gateway import LowerFailure, LowerResult
from .job import MODES, parse_snapshot
from .jobspec import JobSpecError, build_spec, job_matches, ours
from .launchpending import LAUNCH_PHASES
from .readside import CommandError, parse_typed_key, resolve_one
from .readside import work_item as render_work_item
from .repair import stored_agent_id
from .restore import JOB_ID_RE
from .sanitize import sanitize_text
from .start import Failure, Services, StartOutput, foreground_code, guarded_foreground
from .statedir import StateError
from .ticketops import account_id

LEASE_WAIT_SECONDS: Final = 30.0
MAX_ANSWER_BYTES: Final = 64 * 1024
RESUME_PHASES: Final = frozenset(LAUNCH_PHASES)


@dataclass(frozen=True)
class ResumeRequest:
    """The arguments of one ``resume`` (Commands)."""

    key: str
    mode: str | None = None
    prompt_file: str | None = None
    dry_run: bool = False
    config_path: str | None = None


def read_answer(path: str | None, stdin: Callable[[], bytes] | None = None) -> str | None:
    """The human's answer: a file, or ``-`` for standard input, read once, at most 64 KiB, strict
    UTF-8 without NUL. Anything else is exit 2 (``invalid_argument``); the text is never echoed."""
    if path is None:
        return None
    raw: bytes | None
    try:
        if path == "-":
            raw = stdin() if stdin is not None else _read_stdin()
        else:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as handle:
                raw = handle.read(MAX_ANSWER_BYTES + 1)
    except (OSError, ValueError) as exc:  # ValueError: a closed standard input
        raise CommandError(
            2, "invalid_argument", "the answer file cannot be read", reason="prompt_file"
        ) from exc
    if raw is None:  # a non-blocking read of a pipe that has a writer and no data yet
        raise CommandError(
            2, "invalid_argument", "the answer file has no data to read", reason="prompt_file"
        )
    if len(raw) > MAX_ANSWER_BYTES:
        raise CommandError(
            2, "invalid_argument", "the answer is longer than 64 KiB", reason="prompt_file"
        )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CommandError(
            2, "invalid_argument", "the answer is not UTF-8 text", reason="prompt_file"
        ) from exc
    if "\x00" in text or not text.strip():
        raise CommandError(
            2, "invalid_argument", "the answer is empty or holds a NUL byte", reason="prompt_file"
        )
    return text


def _read_stdin() -> bytes:
    stream = sys.stdin
    buffer = getattr(stream, "buffer", None)  # None: standard input is closed
    if buffer is None:
        raise OSError("standard input is not available")
    return buffer.read(MAX_ANSWER_BYTES + 1)


def _not_active(
    phase: str, hint: str | None = None, **details: Any
) -> Failure:  # exit 20 ``not_active``
    body: dict[str, Any] = {"phase": phase, **details}
    if hint is not None:
        body["hint"] = hint
    return Failure.own(
        20, "refused", "the work item cannot be resumed", reason="not_active", details=body
    )


def _live(agent_id: str, job_id: object, job_status: str | None = None) -> Failure:
    """Exit 20 ``live``: ``details`` are ``agent_id`` and ``job_id`` where known, and
    ``job_status`` when the live thing is a job."""
    details: dict[str, Any] = {"agent_id": agent_id}
    if isinstance(job_id, str) and JOB_ID_RE.fullmatch(job_id):
        details["job_id"] = job_id
    if job_status is not None:
        details["job_status"] = job_status
    message = "a job of this item is running" if job_status else "the agent is live"
    return Failure.own(20, "refused", message, reason="live", details=details)


class Resume:
    def __init__(
        self,
        services: Services,
        request: ResumeRequest,
        *,
        answer: str | None = None,
    ) -> None:
        self.svc = services
        self.req = request
        self.cfg = services.config
        self.data = services.config.data
        self.answer = answer
        self.lease: Any = None
        self.warnings: list[dict[str, str]] = []
        self._delivery_failed = False

    # --- driver ---------------------------------------------------------------------------------

    def run(self) -> StartOutput:
        try:
            output = self._run()
        except BaseException:
            self._drop_lease()
            raise
        output.after_print = self._finish
        return output

    def _finish(self) -> None:
        try:
            if self.svc.store is not None and not self.req.dry_run and not self._delivery_failed:
                held = [self.lease] if self.lease is not None else []
                outbox.deliver(self.svc.store, self.svc.hooks, *held)
        finally:
            self._drop_lease()

    def _drop_lease(self) -> None:
        lease, self.lease = self.lease, None
        if lease is not None:
            lease.release()

    # --- small helpers --------------------------------------------------------------------------

    def _call(
        self,
        tool: str,
        args: Sequence[str],
        *,
        subject: Subject = Subject.NAMED,
        attempt: Attempt | None = None,
    ) -> tuple[LowerResult, LowerOutcome]:
        try:
            result = self.svc.gateway.call(tool, args, attempt=attempt, check=False)
        except LowerFailure as exc:
            raise Failure.from_lower(exc) from exc
        return result, map_lower(result, CallContext(subject=subject))

    def _read(self, tool: str, args: Sequence[str]) -> dict[str, Any]:
        result, outcome = self._call(tool, args)
        if not outcome.ok:
            raise Failure.from_outcome(outcome)
        try:
            return result.require_object()
        except LowerFailure as exc:
            raise Failure.from_lower(exc) from exc

    @property
    def _actor(self) -> str:
        return self.svc.actor

    def _ids(self) -> list[str]:
        return list(self.svc.decision_ids)

    # --- the run --------------------------------------------------------------------------------

    def _run(self) -> StartOutput:
        store = self.svc.store
        if store is None or self.svc.leases is None:
            parse_typed_key(self.req.key)  # a value that is not a key is exit 2, not exit 10
            raise CommandError(10, "not_found", "there is no work item store")
        work_id = resolve_one(store.conn, self.req.key)
        if not self.req.dry_run:
            self.lease = self.svc.leases.acquire("ticket", work_id, timeout=LEASE_WAIT_SECONDS)
        item = workstore.load_item(store.conn, work_id)
        if item is None:
            raise CommandError(10, "not_found", "no such work item")
        self._check_item(item)
        agent_id, adopted = self._find_agent(item)
        held_job = self._stored_job_check(item, agent_id)
        if not self.data["jobs"]["enabled"]:
            self._check_foreground()
        mode = self._mode(item, agent_id)
        snapshot, unattended = self._snapshot(item, mode)
        if unattended:
            self._check_reporter(item)
        if self.req.dry_run:
            return self._output(item, mode, None, dry_run=True)
        assert self.lease is not None
        self._take_claim(item)
        if not self.data["jobs"]["enabled"]:
            return self._foreground(item, snapshot, mode, agent_id, adopted)
        job = self._enqueue(item, held_job, snapshot, agent_id, adopted)
        return self._output(item, mode, job, dry_run=False)

    # --- refusals before anything is written ----------------------------------------------------

    def _check_item(self, item: sqlite3.Row) -> None:
        phase = str(item["phase"])
        if phase not in RESUME_PHASES:
            hint = (
                "sync"
                if phase == "applying"
                else "start"
                if phase in ("failed", "stopped")
                else None
            )
            raise _not_active(phase, hint)
        reasons = {e.get("reason") for e in _entries(item["attention"])}
        if "ticket_diverged" in reasons:
            raise _not_active(phase, "stop")
        assert self.svc.store is not None
        if workstore.open_pending_ids(self.svc.store.conn, str(item["id"]), "launch"):
            raise _not_active(phase, "confirm")

    def _find_agent(self, item: sqlite3.Row) -> tuple[str, bool]:
        """The parked agent to continue: the stored id, else an adopted one. Returns the id and
        whether it was adopted (to be stored). A live agent is ``live``; no agent is
        ``not_active``."""
        phase = str(item["phase"])
        agent_id = stored_agent_id(item)
        adopted = False
        if agent_id is None:
            found = adopt(self.svc.gateway, item)
            if found.result != "adopted" or found.agent_id is None:
                raise _not_active(phase, "start" if found.result == "none" else "sync")
            agent_id, adopted = found.agent_id, True
        result, outcome = self._call(
            "agent-spawn", ["show", agent_id, "--json"], subject=Subject.STORED_AGENT
        )
        if result.exit_code == 10:
            raise _not_active(phase, "sync", agent_status=_lower_status(result))
        if not outcome.ok:
            raise Failure.from_outcome(outcome)
        data = result.data if isinstance(result.data, dict) else {}
        agent: Any = data.get("agent")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        status = agent.get("status") if isinstance(agent, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        self._runs: Any = data.get("runs")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if status in ("live", "launching"):
            raise _live(agent_id, _stored_job(item).get("id"))
        if status != "parked":
            raise _not_active(phase, "sync", agent_status=sanitize_text(str(status), limit=64))
        return agent_id, adopted

    def _mode(self, item: sqlite3.Row, agent_id: str) -> str:
        """``--mode``, else the mode of the agent's last run that was not a promotion, else the
        mode of the stored snapshot."""
        _ = agent_id
        if self.req.mode is not None:
            return self.req.mode
        runs = getattr(self, "_runs", None)
        if isinstance(runs, list):
            for run in reversed(runs):  # pyright: ignore[reportUnknownVariableType]
                if isinstance(run, dict) and run.get("promoted") is not True:  # pyright: ignore[reportUnknownMemberType]
                    mode = run.get("mode")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
                    if mode in MODES:
                        return str(mode)  # pyright: ignore[reportUnknownArgumentType]
        return parse_snapshot(item["settings"]).mode

    def _snapshot(self, item: sqlite3.Row, mode: str) -> tuple[dict[str, Any], bool]:
        """The snapshot with ``mode``, ``unattended``, ``setting_sources`` and ``actor`` of this
        resume (Unattended runs: one definition, the resume's own actor and mode; a human who
        answers a blocked headless agent makes the run attended again)."""
        parse_snapshot(item["settings"])  # a corrupt snapshot is a corrupt store, never edited
        stored: dict[str, Any] = json.loads(item["settings"])
        unattended = preconditions.is_unattended(mode, self._actor)
        repo = item["repo"]
        stored.update(
            {
                "mode": mode,
                "unattended": unattended,
                "setting_sources": self.cfg.setting_sources(unattended=unattended, repo_id=repo),
                "actor": self._actor,
            }
        )
        return stored, unattended

    def _check_reporter(self, item: sqlite3.Row) -> None:
        """Unattended runs (b): a live read of the reporter; ``_job`` repeats it at every prompt."""
        site, key = str(item["site"]), str(item["key"])
        board = self.data["boards"].get(item["board"]) or {}
        me = self._read("ticketctl", ["whoami", "--site", site, "--json"]).get("account_id")
        ticket = self._read(
            "ticketctl", ["get", key, "--site", site, "--fields", "reporter", "--json"]
        )
        tickets = ticket.get("tickets")  # pyright: ignore[reportUnknownMemberType]
        first = tickets[0] if isinstance(tickets, list) and tickets else {}  # pyright: ignore[reportUnknownVariableType]
        reporter = first.get("reporter") if isinstance(first, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        reporter_id = account_id(reporter)
        if not preconditions.reporter_trusted(
            reporter_id,
            me if isinstance(me, str) and me else None,
            board.get("trusted_authors") or [],
        ):
            raise Failure.own(
                20,
                "refused",
                "the reporter of the ticket is not trusted for an unattended run",
                reason="untrusted_reporter",
                details={
                    "reporter": sanitize_text(reporter_id, limit=256) if reporter_id else None
                },
            )

    def _stored_job_check(self, item: sqlite3.Row, agent_id: str) -> dict[str, Any] | None:
        """The stored queue job, when it is held with ``exit_13`` (returned: it is retried). A
        job held for another reason is ``not_active``; a running job is ``live``; no job, a
        terminal one or a pruned one (exit 10) is ``None`` (a new job is added)."""
        if not self.data["jobs"]["enabled"]:
            return None
        stored = _stored_job(item)
        job_id = stored.get("id")
        if stored.get("foreground") is True or not isinstance(job_id, str):
            return None
        if JOB_ID_RE.fullmatch(job_id) is None:
            raise StateError("state_corrupt", "the stored job id is malformed")
        result, outcome = self._call(
            "jobsctl", ["show", job_id, "--json"], subject=Subject.STORED_JOB
        )
        if result.exit_code == 10:
            return None
        if not outcome.ok:
            raise Failure.from_outcome(outcome)
        job = result.data if isinstance(result.data, dict) else {}
        status = job.get("status")  # pyright: ignore[reportUnknownMemberType]
        if status == "held":
            reason = job.get("hold_reason")  # pyright: ignore[reportUnknownMemberType]
            if reason != "exit_13":
                raise _not_active(
                    str(item["phase"]),
                    "jobsctl release",
                    hold_reason=sanitize_text(str(reason), limit=64),
                )
            attempt = job.get("attempt")  # pyright: ignore[reportUnknownMemberType]
            if (
                job.get("id") != job_id  # pyright: ignore[reportUnknownMemberType]
                or not ours(job)  # pyright: ignore[reportUnknownArgumentType]
                or isinstance(attempt, bool)
                or not isinstance(attempt, int)
            ):
                raise Failure.own(
                    12,
                    "lower_failed",
                    "jobsctl showed a held job that is not this item's",
                    tool="jobsctl",
                    details={"cause": "bad_output"},
                )
            return {"id": job_id, "attempt": attempt}
        if status == "running":
            raise _live(agent_id, job_id, "running")
        return None

    # --- the claim ------------------------------------------------------------------------------

    def _take_claim(self, item: sqlite3.Row) -> None:
        """Renew the claim; a refused renewal (it lapsed) tries a new ``claim``. Only a refusal
        of that (another holder, ``done``, ``gone``, ``skipped``, ``hidden``) is ``claim_lost``."""
        assert self.svc.claims is not None and self.svc.store is not None
        claims = self.svc.claims
        site, key, work_id = str(item["site"]), str(item["key"]), str(item["id"])
        try:
            result = claims.claim(site, key, renew=True, work_id=work_id)
            if not result.held and result.status == "refused":
                result = claims.claim(site, key, work_id=work_id)
                if result.status == "refused":
                    raise Failure.own(
                        20,
                        "refused",
                        "the claim on the ticket cannot be taken again",
                        reason="claim_lost",
                        details={"lower_reason": result.reason or "refused"},
                    )
        except ClaimError as exc:
            raise Failure.own(2, "invalid_argument", str(exc), reason="invalid_argument") from exc
        if not result.held or result.claim is None:
            raise Failure.own(
                12,
                "lower_failed",
                "the claim could not be confirmed",
                tool="ticket-queue",
                details={"cause": "claim_unresolved"},
            )
        with self.svc.store.transaction(self.lease) as conn:
            store_claim(conn, work_id, result.claim)

    # --- the job --------------------------------------------------------------------------------

    def _fields(
        self, snapshot: dict[str, Any], agent_id: str, adopted: bool, job: dict[str, Any] | None
    ) -> dict[str, Any]:
        fields: dict[str, Any] = {"settings": snapshot, "run_started_at": workstore.now_ts()}
        if self.answer is not None:
            fields["pending_answer"] = self.answer
        if adopted:
            fields["agent"] = {"id": agent_id, "status": "parked", "needs_attention": None}
        if job is not None:
            fields["job"] = job
        return fields

    def _store(self, item: sqlite3.Row, fields: dict[str, Any], *, job_added: bool) -> None:
        assert self.svc.store is not None
        work_id = str(item["id"])
        with self.svc.store.transaction(self.lease) as conn:
            workstore.update_item(conn, work_id, **fields)
            if job_added:
                attention_store.clear_on(conn, work_id, Trigger.JOB_ADDED)

    def _enqueue(
        self,
        item: sqlite3.Row,
        held: dict[str, Any] | None,
        snapshot: dict[str, Any],
        agent_id: str,
        adopted: bool,
    ) -> dict[str, Any]:
        if held is not None:
            return self._retry(item, held, snapshot, agent_id, adopted)
        return self._add(item, snapshot, agent_id, adopted)

    def _retry(
        self,
        item: sqlite3.Row,
        held: dict[str, Any],
        snapshot: dict[str, Any],
        agent_id: str,
        adopted: bool,
    ) -> dict[str, Any]:
        """``jobsctl retry <id> --attempt N`` of the job held with ``exit_13`` (same job id)."""
        job = {"id": held["id"], "status": "queued", "foreground": False}
        # the retried job reads the snapshot and the answer from the store, so they come first
        self._store(item, self._fields(snapshot, agent_id, adopted, job), job_added=False)
        audit = self._audit(item, "retry")
        args = ["retry", held["id"], "--attempt", str(held["attempt"]), "--actor", self._actor]
        args += [f"--decision-id={d}" for d in self._ids()] + ["--json"]
        try:
            result, outcome = self._call("jobsctl", args, subject=Subject.STORED_JOB, attempt=audit)
        except Failure as failure:
            _finish(audit, "unknown" if failure.transient else "failed")
            raise
        if not outcome.ok:
            _finish(audit, "unknown" if outcome.transient else "failed")
            raise Failure.from_outcome(outcome)
        _finish(audit, "ok")
        _ = result
        assert self.svc.store is not None
        with self.svc.store.transaction(self.lease) as conn:
            attention_store.clear_on(conn, str(item["id"]), Trigger.JOB_ADDED)
            attention_store.clear_attention(conn, str(item["id"]), "job_held")
        return job

    def _add(
        self, item: sqlite3.Row, snapshot: dict[str, Any], agent_id: str, adopted: bool
    ) -> dict[str, Any]:
        """``jobsctl add`` with the flags of Start order step 11; an existing job is accepted
        only when its whole object equals the one these flags create."""
        work_id = str(item["id"])
        try:
            spec = build_spec(
                work_id=work_id,
                key=work_id[len(str(item["site"])) + 1 :],
                queue=self.data["jobs"]["queue"],
                state_dir=self.svc.state_dir,
                kill_grace=self.data["jobs"]["kill_grace"],
                pass_env=self.data["jobs"]["pass_env"],
                executable=self.svc.executable,
                config_path=self.req.config_path,
                actor=self._actor,
                decision_ids=self._ids(),
            )
        except JobSpecError as exc:
            raise Failure.own(2, "invalid_argument", str(exc), reason="invalid_config") from exc
        try:
            os.mkdir(self.svc.state_dir / "jobs", 0o700)
        except FileExistsError:
            pass
        audit = self._audit(item, "add")
        try:
            result, outcome = self._call("jobsctl", spec.add_args(), attempt=audit)
        except Failure as failure:
            _finish(audit, "unknown" if failure.transient else "failed")
            raise
        data = result.data if isinstance(result.data, dict) else {}
        job = data.get("job")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if not outcome.ok:
            _finish(audit, "unknown" if outcome.transient else "failed")
            raise Failure.from_outcome(outcome)
        if not isinstance(job, dict) or not isinstance(job.get("id"), str):  # pyright: ignore[reportUnknownMemberType]
            _finish(audit, "unknown")  # ok without a job id: the job may exist
            raise Failure.own(
                12,
                "lower_failed",
                "jobsctl printed no job",
                tool="jobsctl",
                details={"cause": "bad_output"},
            )
        created = data.get("created") is True  # pyright: ignore[reportUnknownMemberType]
        _finish(audit, "ok", created)
        if not created:
            held = self._existing(item, job, spec, agent_id)  # pyright: ignore[reportUnknownArgumentType]
            if held is not None:
                return self._retry(item, held, snapshot, agent_id, adopted)
        status = job.get("status")  # pyright: ignore[reportUnknownMemberType]
        stored = {
            "id": job["id"],
            "status": status if isinstance(status, str) and status else "queued",
            "foreground": False,
        }
        self._store(item, self._fields(snapshot, agent_id, adopted, stored), job_added=True)
        return stored

    def _existing(
        self, item: sqlite3.Row, job: dict[str, Any], spec: Any, agent_id: str
    ) -> dict[str, Any] | None:
        """A job ``jobsctl add`` found under the unique key (``created: false``). It must be this
        item's and equal to the one these flags create; then by status: ``queued`` is accepted
        (warning ``existing_job``); ``running`` and ``starting`` are ``live``; ``held`` with
        ``exit_13`` is returned to be retried at its attempt (a crash between ``add`` and the
        store must not dead-end); anything else is ``job_key_taken``."""
        job_id = job.get("id")
        status = job.get("status")
        if ours(job) and job_matches(job, spec):
            if status == "queued":
                self.warnings.append(
                    {"code": "existing_job", "message": "an identical job already existed"}
                )
                return None
            if status in ("running", "starting"):
                raise _live(agent_id, job_id, str(status))
            attempt = job.get("attempt")
            if (
                status == "held"
                and job.get("hold_reason") == "exit_13"
                and isinstance(job_id, str)
                and JOB_ID_RE.fullmatch(job_id)
                and isinstance(attempt, int)
                and not isinstance(attempt, bool)
            ):
                return {"id": job_id, "attempt": attempt}
        raise Failure.own(
            20,
            "refused",
            "another job holds the unique key of this ticket",
            reason="job_key_taken",
            details={"job_id": sanitize_text(str(job_id), limit=128)},
        )

    def _audit(self, item: sqlite3.Row, step: str) -> Attempt:
        _ = step
        return Attempt.begin(
            self.svc.state_dir,
            actor=self._actor,
            decision_id=self._ids(),
            target=str(item["id"]),
            action="resume",
            inputs={"work_id": str(item["id"])},
        )

    # --- no jobsctl -----------------------------------------------------------------------------

    def _check_foreground(self) -> None:
        """Without jobsctl the job runs in this process: only a human, and only with a runner."""
        if not self.svc.human or self.svc.foreground is None:
            raise Failure.own(
                2,
                "invalid_argument",
                "a resume without jobsctl needs a human actor",
                reason="invalid_combination",
            )

    def _foreground(
        self,
        item: sqlite3.Row,
        snapshot: dict[str, Any],
        mode: str,
        agent_id: str,
        adopted: bool,
    ) -> StartOutput:
        """Without jobsctl the job command runs in this process (Start order step 11)."""
        runner = self.svc.foreground
        assert self.svc.leases is not None and self.svc.store is not None
        assert runner is not None  # _check_foreground
        pid = os.getpid()
        job = {
            "id": None,
            "status": "running",
            "foreground": True,
            "pid": pid,
            "pid_start": self.svc.leases.probe.start_of(pid),
        }
        self._store(item, self._fields(snapshot, agent_id, adopted, job), job_added=True)
        work_id = str(item["id"])
        guarded_foreground(self._deliver_now)
        guarded_foreground(self._drop_lease)
        code = foreground_code(runner, work_id)
        shown = {"id": None, "foreground": True, "exit_code": code}
        return self._output(item, mode, shown, dry_run=False, exit_code=code)

    def _deliver_now(self) -> None:
        assert self.svc.store is not None
        try:
            outbox.deliver(self.svc.store, self.svc.hooks, self.lease)
        except BaseException:
            self._delivery_failed = True
            raise

    # --- output ---------------------------------------------------------------------------------

    def _output(
        self,
        item: sqlite3.Row,
        mode: str,
        job: dict[str, Any] | None,
        *,
        dry_run: bool,
        exit_code: int = 0,
    ) -> StartOutput:
        assert self.svc.store is not None
        store = self.svc.store
        row = workstore.load_item(store.conn, str(item["id"]))
        assert row is not None
        work = render_work_item(store, store.conn, row, durations.format_ts(durations.now()))
        shown = {k: v for k, v in work.items() if k not in ("pending_records", "events")}
        data = {
            "work": shown,
            "mode": mode,
            "job": job,
            "pending": None,
            "warnings": list(self.warnings),
            "dry_run": dry_run,
        }
        key = sanitize_text(str(item["key"]), limit=64)
        head = f"would resume {key} ({mode})" if dry_run else f"resumed {key} ({mode})"
        lines = [sanitize_text(head)]
        lines += [sanitize_text(f"  warning: {w['code']}") for w in self.warnings]
        return StartOutput(exit_code, data, lines)


def _entries(raw: Any) -> list[dict[str, Any]]:
    try:
        loaded = json.loads(raw) if isinstance(raw, str) else []
    except ValueError:
        return []
    return [e for e in loaded if isinstance(e, dict)] if isinstance(loaded, list) else []  # pyright: ignore[reportUnknownVariableType]


def _stored_job(item: sqlite3.Row) -> dict[str, Any]:
    try:
        stored = json.loads(item["job"]) if item["job"] else None
    except ValueError:
        stored = None
    return stored if isinstance(stored, dict) else {}  # pyright: ignore[reportUnknownVariableType]


def _lower_status(result: LowerResult) -> str | None:
    lower = result.failure().lower_error
    details = lower.get("details") if isinstance(lower, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    status = details.get("status") if isinstance(details, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    return status if isinstance(status, str) and len(status) <= 64 else None


def _finish(attempt: Attempt, result: str, changed: bool | None = None) -> None:
    try:
        if result == "unknown":
            attempt.finish(result, changed=None)
        else:
            attempt.finish(result, changed=bool(changed) if changed is not None else result == "ok")
    except StateError:
        pass  # a failed finish is a warning: the change stands
