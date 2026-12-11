"""The job command (docs/interface.md, Job command; Slot contract): ``ticket-work _job WORK_ID``.

``JobCommand.run`` launches, resumes or waits for the implement agent of one work item and maps
the outcome to the job's exit code and to the work item (the outcome table). It runs under
jobsctl (``JOBSCTL_JOB_ID`` is set) or in the foreground of a start without jobs (the stored
foreground marker names this process); ``ForegroundJob`` is the runner of that second case.

Security notes (every value below that comes from a ticket, an agent or a sibling is untrusted):

* Ticket text reaches the agent only through the prompt file (and the input file). The argv of
  every call holds ticket-work's own validated facts and no ticket text; the facts are checked
  against the prompt builder's grammar before they are used, and a value that starts with ``-`` is
  never passed as a flag value.
* The agent's environment is the fixed base plus ``agent.env_allowlist``, passed as names with
  ``--env-allowlist-only``; ``jobs.pass_env`` names are never added.
* The answer of ``agent-spawn`` is read from its standard output, not from the result file: that
  file lies in a directory the agent can write to. The result file is created and deleted only
  because the sibling's contract takes a path.
* Nothing waits while a ticket lease is held for longer than a short store section: the agent
  call itself runs with no lease.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from . import (
    attention_store,
    bundle,
    durations,
    outbox,
    preconditions,
    prompt,
    workstore,
)
from .adoption import AGENT_ID_RE, adopt, agent_state
from .artifact import ArtifactError, validate_artifact
from .attention import AttentionError
from .audit import Attempt
from .claims import SITE_RE, Outcome, decide
from .exits import CallContext, LowerOutcome, Subject, map_lower
from .gateway import LowerFailure, LowerResult
from .hook_payloads import WorkRef, build_payload
from .hooks import DECISION_ID_RE, MAX_DECISION_IDS, HookError
from .jobspec import OWNER_LABEL, ours, unique_key
from .keys import is_key
from .restore import JOB_ID_RE, OWN_JOB_ENV, TERMINAL_JOB_STATUSES
from .sanitize import sanitize_text
from .start import Failure, Services
from .startseams import RestoreRequest
from .statedir import StateError
from .ticketops import account_id, first_ticket

JOB_ACTOR: Final = "auto:ticket-work"
LEASE_WAIT_SECONDS: Final = 60.0
JOB_PHASES: Final = ("starting", "working", "in_review")
MODES: Final = ("interactive", "headless")
SANDBOX_LEVELS: Final = ("off", "preferred", "required")
SETTING_SOURCES: Final = ("user", "project", "local")
# The fixed base of ``--env-allowlist-only`` (Slot contract, Safety settings): these names, and the
# names that begin ``LC_``, when the job environment has them.
BASE_ENV_NAMES: Final = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "TERM", "TZ")
ENV_NAME_RE: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
LOCALE_NAME_RE: Final = re.compile(r"LC_[A-Z0-9_]{1,120}")
SKILL_RE: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")
MODEL_RE: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/\[\]-]{0,127}")
DURATION_RE: Final = re.compile(r"[0-9]{1,6}(ms|s|m|h|d)")
PATH_RE: Final = re.compile(r"/[^\x00\n]{0,4095}")
UNTRUSTED_TEXT_LIMIT: Final = 65536
# the detail of the attention ``agent_failed`` for the table's rows 6
OUTCOME_NAMES: Final = {14: "unreported", 16: "timeout", 17: "lost", 18: "failed"}
THIRD_PARTY_RE: Final = re.compile(r"third_party_[a-z0-9_]{1,40}|tearing_down|live")
TICKET_PROMPT_FIELDS: Final = "key,title,description,acceptance_criteria,parent,epic,links,comments"


@dataclass(frozen=True)
class Snapshot:
    """The settings snapshot of the work item (Job command), validated: a stored value that does
    not fit its grammar is a corrupt store, never a flag."""

    mode: str
    skill: str
    sandbox: str
    permission_profile: str | None
    setting_sources: tuple[str, ...]
    env_allowlist: tuple[str, ...]
    plugin_dirs: tuple[str, ...]
    model: str | None
    timeout: str | None
    unattended: bool
    actor: str
    decision_ids: tuple[str, ...]


def _corrupt(what: str) -> StateError:
    return StateError("state_corrupt", f"the stored settings snapshot has a bad {what}")


def _optional(value: Any, pattern: re.Pattern[str], what: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise _corrupt(what)
    return value


def _names(value: Any, what: str, pattern: re.Pattern[str]) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or len(value) > 256:  # pyright: ignore[reportUnknownArgumentType]
        raise _corrupt(what)
    out: list[str] = []
    for entry in value:  # pyright: ignore[reportUnknownVariableType]
        if not isinstance(entry, str) or pattern.fullmatch(entry) is None:
            raise _corrupt(what)
        if entry not in out:
            out.append(entry)
    return tuple(out)


def parse_snapshot(raw: object) -> Snapshot:
    try:
        data = json.loads(raw) if isinstance(raw, str) else None
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise StateError("state_corrupt", "the stored settings snapshot is not an object")
    snap: Mapping[str, Any] = data  # pyright: ignore[reportUnknownVariableType]
    mode, sandbox = snap.get("mode"), snap.get("sandbox")
    if mode not in MODES or sandbox not in SANDBOX_LEVELS:
        raise _corrupt("mode or sandbox")
    skill = snap.get("skill")
    if not isinstance(skill, str) or SKILL_RE.fullmatch(skill) is None:
        raise _corrupt("skill")
    sources = snap.get("setting_sources")
    if not isinstance(sources, list) or any(  # pyright: ignore[reportUnknownVariableType]
        s not in SETTING_SOURCES
        for s in sources  # pyright: ignore[reportUnknownVariableType]
    ):
        raise _corrupt("setting sources")
    unattended = snap.get("unattended")
    if not isinstance(unattended, bool):
        raise _corrupt("unattended flag")
    actor = snap.get("actor")
    if (
        not isinstance(actor, str)
        or not 1 <= len(actor) <= 128
        or "\n" in actor
        or actor.startswith("-")
    ):
        raise _corrupt("actor")
    ids = _names(snap.get("decision_ids"), "decision ids", DECISION_ID_RE)
    timeout = _optional(snap.get("timeout"), DURATION_RE, "timeout")
    if timeout is not None and durations.parse_duration(timeout) is None:
        raise _corrupt("timeout")
    return Snapshot(
        mode=mode,
        skill=skill,
        sandbox=sandbox,
        permission_profile=_optional(snap.get("permission_profile"), PATH_RE, "permission profile"),
        setting_sources=tuple(sources),  # pyright: ignore[reportUnknownArgumentType]
        env_allowlist=_names(snap.get("env_allowlist"), "environment allowlist", ENV_NAME_RE),
        plugin_dirs=_names(snap.get("plugin_dirs"), "plugin directories", PATH_RE),
        model=_optional(snap.get("model"), MODEL_RE, "model"),
        timeout=timeout,
        unattended=unattended,
        actor=actor,
        decision_ids=ids,
    )


def _unattended(snap: Snapshot) -> bool:
    """Unattended runs: the stored flag (``start --auto`` stores true) or the definition itself, a
    ``headless`` mode or an ``auto:`` actor; a stored false never weakens the definition."""
    return snap.unattended or preconditions.is_unattended(snap.mode, snap.actor)


def agent_env_names(snap: Snapshot, environ: Mapping[str, str]) -> list[str]:
    """The names of ``--env-allowlist-only``: the fixed base and ``LC_*`` names present in the job
    environment, then ``agent.env_allowlist``. ``jobs.pass_env`` is not consulted. ``PATH`` is
    always named, so the flag is never absent."""
    names: list[str] = [n for n in BASE_ENV_NAMES if n in environ]
    names += sorted(n for n in environ if LOCALE_NAME_RE.fullmatch(n))
    names += list(snap.env_allowlist)
    if "PATH" not in names:
        names.insert(0, "PATH")
    out: list[str] = []
    for name in names:
        if name not in out and ENV_NAME_RE.fullmatch(name):
            out.append(name)
    return out


@dataclass
class _Prompts:
    """The files of one launch or resume call; ``remove`` deletes every one that exists."""

    state_dir: Path
    prompt: Path | None = None
    input: Path | None = None
    result: Path | None = None

    def remove(self) -> None:
        first: BaseException | None = None
        for path in (self.prompt, self.input, self.result):
            if path is None:
                continue
            try:
                prompt.remove_prompt_file(self.state_dir, path)
            except BaseException as exc:  # noqa: BLE001 - every file gets its turn
                first = first or exc
        self.prompt = self.input = self.result = None
        if first is not None and not isinstance(first, (OSError, prompt.PromptError, StateError)):
            raise first


class JobCommand:
    """One run of ``_job`` for ``work_id``. ``run`` returns the job's exit code or raises a
    ``Failure`` (an error envelope with its own exit code)."""

    def __init__(
        self,
        services: Services,
        work_id: str,
        *,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        assert services.store is not None and services.leases is not None
        self.svc = services
        self.data = services.config.data
        self.work_id = work_id
        self.environ: dict[str, str] = dict(os.environ if environ is None else environ)
        self.job_id: str | None = self.environ.get(OWN_JOB_ENV) or None
        self.outcome = "unknown"
        self._me: dict[str, str | None] = {}

    # --- small helpers ------------------------------------------------------------------------

    @property
    def store(self) -> Any:
        return self.svc.store

    def _call(
        self, tool: str, args: Sequence[str], *, subject: Subject = Subject.OTHER, **kw: Any
    ) -> tuple[LowerResult, LowerOutcome]:
        try:
            result = self.svc.gateway.call(tool, args, check=False, **kw)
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

    def _lease(self) -> Any:
        assert self.svc.leases is not None
        return self.svc.leases.acquire(
            "ticket", self.work_id, timeout=LEASE_WAIT_SECONDS, timeout_reason="lease_timeout"
        )

    def _load(self) -> sqlite3.Row:
        item = workstore.load_item(self.store.conn, self.work_id)
        if item is None:
            raise Failure.own(
                20, "refused", "the work item does not exist", reason="not_current_job"
            )
        return item

    def _ids(self, snap: Snapshot, extra: Sequence[str] = ()) -> list[str]:
        ids: list[str] = []
        for value in (*snap.decision_ids, *extra):
            if value not in ids and DECISION_ID_RE.fullmatch(value):
                ids.append(value)
        starter = f"start-by:{snap.actor}"
        if not any(i.startswith("start-by:") for i in ids) and DECISION_ID_RE.fullmatch(starter):
            ids.append(starter)
        return ids[:MAX_DECISION_IDS]

    def _ref(self, item: sqlite3.Row, snap: Snapshot, ids: Sequence[str]) -> WorkRef:
        return WorkRef(
            work_id=self.work_id,
            repo=str(item["repo"]),
            board=str(item["board"]),
            site=str(item["site"]),
            key=str(item["key"]),
            phase=str(item["phase"]),
            actor=snap.actor,
            decision_ids=list(ids),
        )

    # --- step 1: lease, load, current ---------------------------------------------------------

    def _enter(self) -> sqlite3.Row:
        lease = self._lease()
        try:
            item = self._load()
            self._check_current(item)
            if self.job_id is not None:
                with self.store.transaction(lease) as conn:
                    workstore.update_item(
                        conn,
                        self.work_id,
                        job={"id": self.job_id, "status": "running", "foreground": False},
                    )
                item = self._load()
            if item["phase"] not in JOB_PHASES:
                raise Failure.own(
                    20,
                    "refused",
                    "the work item is not in a phase a job runs in",
                    reason="not_active",
                    details={"phase": str(item["phase"])},
                )
            return item
        finally:
            lease.release()

    def _not_current(self, why: str) -> Failure:
        return Failure.own(
            20,
            "refused",
            "this process is not the current job of the work item",
            reason="not_current_job",
            details={"why": why},
        )

    def _check_current(self, item: sqlite3.Row) -> None:
        try:
            stored = json.loads(item["job"]) if item["job"] else None
        except ValueError:
            stored = None
        marker: Mapping[str, Any] = stored if isinstance(stored, dict) else {}  # pyright: ignore[reportUnknownVariableType]
        if self.job_id is None:
            assert self.svc.leases is not None
            pid = os.getpid()
            if (
                marker.get("foreground") is not True
                or marker.get("pid") != pid
                or marker.get("pid_start") != self.svc.leases.probe.start_of(pid)
            ):
                raise self._not_current("foreground_marker")
            return
        if marker.get("foreground") is True or JOB_ID_RE.fullmatch(self.job_id) is None:
            raise self._not_current("job_id")
        stored_id = marker.get("id")
        if isinstance(stored_id, str) and stored_id != self.job_id:
            raise self._not_current("stored_job")
        result, outcome = self._call(
            "jobsctl", ["show", f"--unique-key={unique_key(self.work_id)}", "--json"]
        )
        data = result.data if isinstance(result.data, dict) else None
        if not outcome.ok or data is None:
            if outcome.ok or result.exit_code == 10:
                raise self._not_current("no_job")
            raise Failure.from_outcome(outcome)
        job: Mapping[str, Any] = data  # pyright: ignore[reportUnknownVariableType]
        if (
            job.get("id") != self.job_id
            or job.get("status") in TERMINAL_JOB_STATUSES
            or not ours(job)
        ):
            raise self._not_current("job")

    # --- the run ------------------------------------------------------------------------------

    def run(self) -> int:
        try:
            try:
                return self._run()
            except HookError as exc:
                raise Failure.own(
                    1, "internal", "a hook payload could not be built", reason="hook_payload"
                ) from exc
            except (AttentionError, prompt.PromptError) as exc:
                raise Failure.own(
                    1, "internal", "the work item holds a value the job cannot use", reason="state"
                ) from exc
        finally:
            self._deliver()

    def _deliver(self) -> None:
        try:
            outbox.deliver(self.svc.store, self.svc.hooks)  # type: ignore[arg-type]
        except StateError:
            pass  # a later command delivers the rows again

    def _run(self) -> int:
        item = self._enter()
        snap = parse_snapshot(item["settings"])
        ids = self._ids(snap)
        found = self._find_agent(item, snap, self._stored_agent(item))
        if found["status"] in ("live", "launching"):
            # a wait builds no prompt: neither the hooks nor the reporter rule apply
            return self._launch_or_resume(item, snap, ids, found)
        early = self._pre_launch(item, snap, ids, found["id"])
        if early is not None:
            return early
        ids = self._ids(snap, self._hook_ids)
        if _unattended(snap):
            self._check_reporter(item, snap, ids, found["id"])
        return self._launch_or_resume(item, snap, ids, found)

    # --- step 2: hooks ------------------------------------------------------------------------

    _hook_ids: tuple[str, ...] = ()

    def _pre_launch(
        self, item: sqlite3.Row, snap: Snapshot, ids: list[str], agent_id: str | None
    ) -> int | None:
        if self._skip_confirmed_hook():
            return None
        payload = build_payload(
            "pre-launch",
            self._ref(item, snap, ids),
            mode=snap.mode,
            skill=snap.skill,
            branch=str(item["branch"]),
            base=str(item["base"]),
        )
        result = self.svc.hooks.run_pre("pre-launch", payload)
        self._hook_ids = result.decision_ids
        if result.verdict == "continue":
            return None
        if result.verdict == "escalate":
            self._hold_launch(item, snap, ids, "pre-launch")
            self.outcome = "escalated"
            return 13
        blocker = result.vetoed_by
        stderr = sanitize_text(blocker.stderr, limit=1024) if blocker is not None else None
        failure = Failure.own(
            11,
            "hook_vetoed",
            "a pre-launch hook vetoed the launch",
            hook="pre-launch",
            hook_stderr=stderr,
            decision_ids=list(result.decision_ids),
        )
        if self._agent_state(item, agent_id) == "never_ran":
            self._restore(item, snap, ids, "job_vetoed", failure)
        else:
            self._set_attention("job_failed", "vetoed")
        raise failure

    def _skip_confirmed_hook(self) -> bool:
        """``confirm`` of a launch record that a ``pre-launch`` hook escalated approves exactly one
        run of this job: the hook that escalated is skipped once (a record is consumed once), as
        ``confirm`` skips the hook named in ``escalated_by`` for a start.

        The record must be the one of this job: ``details.job_id`` equals ``JOBSCTL_JOB_ID`` (a
        record confirmed for another job, or an earlier job of the item, approves nothing here; a
        foreground run has no held job and never skips). ``details.attempt`` is the attempt that
        was held; it is not compared, because whether ``jobsctl retry`` advances the attempt is
        not verifiable offline (the job id is what binds the record to the retried job).

        ``stop`` and a restart consume every confirmed launch record of the item
        (``workstore.consume_confirmed_launches``), so that a confirmed record that was never used
        cannot approve a later run."""
        if self.job_id is None:
            return False
        lease = self._lease()
        try:
            with self.store.transaction(lease) as conn:
                row = conn.execute(
                    "SELECT id FROM pending WHERE work_id = ? AND action = 'launch' "
                    "AND status = 'confirmed' AND escalated_by = 'pre-launch' "
                    "AND json_extract(details, '$.job_id') = ? "
                    "AND COALESCE(json_extract(details, '$.consumed'), 0) = 0 "
                    "ORDER BY created DESC, id LIMIT 1",
                    (self.work_id, self.job_id),
                ).fetchone()
                if row is None:
                    return False
                workstore.update_pending(
                    conn,
                    row[0],
                    details={**workstore.pending_details(conn, row[0]), "consumed": True},
                )
                return True
        finally:
            lease.release()

    def _hold_launch(
        self, item: sqlite3.Row, snap: Snapshot, ids: Sequence[str], escalated_by: str | None
    ) -> None:
        """Escalation of a ``pre-launch`` hook (or of agent-spawn's own launch): the attention
        ``job_held``, a pending record of action ``launch`` and ``post-pending``; the job is held
        by jobsctl through its exit 13."""
        expiry = durations.parse_duration(self.data["pending"]["expiry"])
        assert expiry is not None
        summary = f"Launch for {item['key']} in {item['repo']} needs a decision"
        lease = self._lease()
        try:
            with self.store.transaction(lease) as conn:
                pending_id = workstore.insert_pending(
                    conn,
                    self.work_id,
                    action="launch",
                    actor=snap.actor,
                    summary=sanitize_text(summary, limit=1024),
                    expires_in=expiry,
                    plan_sha256={},
                    launch_sha256=item["launch_sha256"],
                    details={"job_id": self.job_id, "reason": "launch_escalated"},
                    escalated_by=escalated_by,
                )
                row = conn.execute(
                    "SELECT expires FROM pending WHERE id = ?", (pending_id,)
                ).fetchone()
                outbox.enqueue(
                    conn,
                    "post-pending",
                    build_payload(
                        "post-pending",
                        self._ref(item, snap, ids),
                        pending_id=pending_id,
                        action="launch",
                        event=None,
                        summary=sanitize_text(summary, limit=1024),
                        reads_third_party=False,
                        tainted=False,
                        expires=row[0],
                        dedupe_key=pending_id,
                    ),
                    state_dir=self.svc.state_dir,
                )
                attention_store.set_attention(
                    conn,
                    self.work_id,
                    "job_held",
                    "launch_escalated",
                    actor=JOB_ACTOR,
                    state_dir=self.svc.state_dir,
                )
        finally:
            lease.release()

    # --- the reporter rule --------------------------------------------------------------------

    def _me_id(self, site: str) -> str | None:
        if site not in self._me:
            data = self._read("ticketctl", ["whoami", "--site", site, "--json"])
            self._me[site] = account_id(data)
        return self._me[site]

    def _check_reporter(
        self, item: sqlite3.Row, snap: Snapshot, ids: Sequence[str], agent_id: str | None
    ) -> None:
        """Unattended runs (b), at every prompt build: the live reporter is the user or trusted."""
        site = self._site(item)
        ticket = first_ticket(
            self._read(
                "ticketctl",
                ["get", str(item["key"]), "--site", site, "--fields", "reporter", "--json"],
            )
        )
        board = self.data["boards"].get(item["board"]) or {}
        reporter_id = account_id(ticket.get("reporter")) if ticket else None
        if ticket is not None and preconditions.reporter_trusted(
            reporter_id, self._me_id(site), board.get("trusted_authors") or []
        ):
            return
        failure = Failure.own(
            20,
            "refused",
            "the reporter of the ticket is not trusted for an unattended run",
            reason="untrusted_reporter",
            details={
                "reporter": None if reporter_id is None else sanitize_text(reporter_id, limit=256)
            },
        )
        if self._agent_state(item, agent_id) == "never_ran":
            self._restore(item, snap, list(ids), "untrusted_reporter", failure)
        raise failure

    @staticmethod
    def _site(item: sqlite3.Row) -> str:
        site = str(item["site"])
        if SITE_RE.fullmatch(site) is None:
            raise StateError("state_corrupt", "the work item has a malformed site")
        return site

    # --- step 3: the agent --------------------------------------------------------------------

    @staticmethod
    def _stored_agent(item: sqlite3.Row) -> str | None:
        try:
            stored = json.loads(item["agent"]) if item["agent"] else None
        except ValueError:
            stored = None
        value = stored.get("id") if isinstance(stored, dict) else None  # pyright: ignore[reportUnknownMemberType]
        if value is None:
            return None
        if not isinstance(value, str) or AGENT_ID_RE.fullmatch(value) is None:
            raise StateError("state_corrupt", "the stored agent id is malformed")
        return value

    def _agent_state(self, item: sqlite3.Row, agent_id: str | None) -> str:
        return agent_state(self.svc.gateway, item, agent_id)

    def _find_agent(
        self, item: sqlite3.Row, snap: Snapshot, agent_id: str | None
    ) -> dict[str, Any]:
        """Step 3. Returns ``{"id": <id or None>, "status": <agent status or None>}``."""
        if agent_id is None:
            adopted = adopt(self.svc.gateway, item)
            if adopted.result == "none":
                return {"id": None, "status": None}
            if adopted.result != "adopted" or adopted.agent_id is None:
                if adopted.ambiguous:
                    self._set_attention("agent_missing", "ambiguous")
                raise Failure.own(
                    12,
                    "lower_failed",
                    "agent adoption could not decide",
                    details={"cause": "adoption_unknown"},
                )
            agent_id = adopted.agent_id
            self._store_agent({"id": agent_id, "status": "parked", "needs_attention": None})
        result, outcome = self._call(
            "agent-spawn", ["show", agent_id, "--json"], subject=Subject.STORED_AGENT
        )
        if result.exit_code == 10:
            status = self._lower_status(result)
            if status == "tearing_down":
                self._set_attention("job_failed", "tearing_down")
            else:
                self._set_attention("agent_missing", None)
            raise Failure.own(
                20,
                "refused",
                "the stored agent is not active",
                reason="not_active",
                details={"agent_status": status},
            )
        if not outcome.ok:
            raise Failure.from_outcome(outcome)
        data = result.data if isinstance(result.data, dict) else {}
        agent: Any = data.get("agent")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        status = agent.get("status") if isinstance(agent, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if status not in ("parked", "live", "launching"):
            raise Failure.own(
                12,
                "lower_failed",
                "the stored agent has a status the job cannot continue",
                details={"cause": "agent_status"},
            )
        return {"id": agent_id, "status": status}

    @staticmethod
    def _lower_status(result: LowerResult) -> str | None:
        lower = result.failure().lower_error
        details = lower.get("details") if isinstance(lower, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        status = details.get("status") if isinstance(details, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        return status if isinstance(status, str) and len(status) <= 64 else None

    # --- step 4: launch, resume, wait ---------------------------------------------------------

    def _launch_or_resume(
        self, item: sqlite3.Row, snap: Snapshot, ids: list[str], found: dict[str, Any]
    ) -> int:
        agent_id: str | None = found["id"]
        status: str | None = found["status"]
        files = _Prompts(self.svc.state_dir)
        lower: LowerFailure | None = None
        result: LowerResult | None = None
        try:
            files.result = prompt.write_prompt_file(self.svc.state_dir, "", max_bytes=0)
            if status in ("live", "launching"):
                assert agent_id is not None
                args = ["wait", agent_id, "--result-file", str(files.result), "--json"]
                action: str | None = None
            else:
                try:
                    self._build_files(item, snap, files, ids)
                    if agent_id is None:
                        self._kind_check(item, snap, files, ids)
                except Failure as failure:
                    if failure.reason == "precondition_failed" or failure.details.get("cause") in (
                        "kind_check",
                        "plugin_unusable",
                    ):
                        self._restore_if_never_ran(item, snap, ids, agent_id, failure)
                    raise
                if agent_id is None:
                    args = self._launch_args(item, snap, files, ids)
                else:
                    args = self._resume_args(item, snap, files, ids, agent_id)
                action = "launch" if agent_id is None else "resume"
            try:
                result = self._agent_call(args, action, snap, ids)
            except LowerFailure as exc:
                lower = exc  # rows 10 and 11 decide below, once the prompt files are gone
        finally:
            files.remove()
        if lower is not None:
            return self._lower_row(
                item, snap, ids, agent_id, None, forced=Failure.from_lower(lower)
            )
        assert result is not None
        return self._classify(item, snap, ids, agent_id, result)

    def _build_files(
        self,
        item: sqlite3.Row,
        snap: Snapshot,
        files: _Prompts,
        ids: Sequence[str],
    ) -> None:
        site = self._site(item)
        ticket = first_ticket(
            self._read(
                "ticketctl",
                [
                    "get",
                    str(item["key"]),
                    "--site",
                    site,
                    "--fields",
                    TICKET_PROMPT_FIELDS,
                    "--comments",
                    str(prompt.MAX_COMMENTS),
                    "--json",
                ],
            )
        )
        if ticket is None:
            raise Failure.own(10, "not_found", "ticketctl returned no ticket for the key")
        try:
            marker = bundle.read_marker()
            facts = prompt.Facts(
                key=str(item["key"]),
                repo=str(item["repo"]),
                branch=str(item["branch"]),
                base=str(item["base"]),
                run_token=str(item["run_token"]),
                skill_marker=marker,
                mode=snap.mode,
                actor=snap.actor,
                draft_pr=True,
                unattended=_unattended(snap),
            )
            board = self.data["boards"].get(item["board"]) or {}
            answer = item["pending_answer"]
            built = prompt.build_prompt(
                ticket,
                facts,
                trusted_authors=board.get("trusted_authors") or [],
                answer=answer if isinstance(answer, str) else None,
            )
            files.prompt = prompt.write_prompt_file(self.svc.state_dir, built.prompt)
            if built.input_text is not None:
                files.input = prompt.write_prompt_file(
                    self.svc.state_dir, built.input_text, max_bytes=prompt.MAX_INPUT_BYTES
                )
        except bundle.BundleError as exc:
            raise Failure.own(
                12,
                "lower_failed",
                "the bundled plugin is unusable",
                reason="plugin_unusable",
                details={"cause": exc.reason},
            ) from exc
        except prompt.PromptTooLarge as exc:
            raise Failure.own(
                20,
                "refused",
                "the prompt is too large",
                reason="precondition_failed",
                details={"rules": ["prompt_too_large"]},
            ) from exc

    def _safe(self, value: str, what: str) -> str:
        """A value that becomes a flag value: it never starts with ``-`` (a flag lookalike)."""
        if not value or value.startswith("-") or "\x00" in value:
            raise StateError("state_corrupt", f"the stored {what} cannot be a flag value")
        return value

    def _common(
        self, item: sqlite3.Row, snap: Snapshot, files: _Prompts, ids: Sequence[str]
    ) -> list[str]:
        """The flags of a launch and of a resume that carry the safety settings (per call)."""
        plugin = bundle.plugin_dir()
        profile = snap.permission_profile or str(bundle.profile_path(plugin))
        args = [
            "--permission-profile",
            self._safe(profile, "permission profile"),
            "--sandbox",
            snap.sandbox,
            "--setting-sources",
            ",".join(snap.setting_sources),
        ]
        for name in agent_env_names(snap, self.environ):
            args += ["--env-allowlist-only", name]
        if snap.model is not None:
            args += ["--model", snap.model]
        if snap.timeout is not None:
            args += ["--timeout", snap.timeout]
        assert files.prompt is not None
        args += ["--prompt-file", str(files.prompt)]
        if files.input is not None:
            args += ["--input-file", str(files.input)]
        return args

    def _identity(self, item: sqlite3.Row, snap: Snapshot, ids: Sequence[str]) -> list[str]:
        """``--actor`` and ``--decision-id`` of an agent call (the snapshot's own)."""
        return [f"--actor={snap.actor}", *(f"--decision-id={d}" for d in ids)]

    def _launch_flags(
        self, item: sqlite3.Row, snap: Snapshot, files: _Prompts, ids: Sequence[str]
    ) -> list[str]:
        key, repo = str(item["key"]), str(item["repo"])
        if not is_key(key):
            raise StateError("state_corrupt", "the work item has a malformed key")
        plugin = bundle.plugin_dir()
        args = [
            "--kind",
            "implement",
            "--mode",
            snap.mode,
            "--repo",
            self._safe(repo, "repository"),
            "--branch",
            self._safe(str(item["branch"]), "branch"),
            "--base",
            self._safe(str(item["base"]), "base"),
            "--worktree",
            "new",
            "--skill",
            snap.skill,
            "--plugin-dir",
            str(plugin),
        ]
        for extra in snap.plugin_dirs:
            args += ["--plugin-dir", self._safe(extra, "plugin directory")]
        args += self._common(item, snap, files, ids)
        args += ["--label", f"ticket={key}", "--label", OWNER_LABEL, "--label", f"repo={repo}"]
        assert files.result is not None
        args += ["--wait", "--result-file", str(files.result), "--json"]
        return args

    def _launch_args(
        self, item: sqlite3.Row, snap: Snapshot, files: _Prompts, ids: Sequence[str]
    ) -> list[str]:
        return [
            "launch",
            *self._launch_flags(item, snap, files, ids),
            *self._identity(item, snap, ids),
        ]

    def _resume_args(
        self,
        item: sqlite3.Row,
        snap: Snapshot,
        files: _Prompts,
        ids: Sequence[str],
        agent_id: str,
    ) -> list[str]:
        args = ["resume", agent_id, "--mode", snap.mode, "--skill", snap.skill]
        args += ["--plugin-dir", str(bundle.plugin_dir())]
        for extra in snap.plugin_dirs:
            args += ["--plugin-dir", self._safe(extra, "plugin directory")]
        args += self._common(item, snap, files, ids)
        assert files.result is not None
        args += ["--wait", "--result-file", str(files.result), "--json"]
        return [*args, *self._identity(item, snap, ids)]

    def _kind_check(
        self, item: sqlite3.Row, snap: Snapshot, files: _Prompts, ids: Sequence[str]
    ) -> None:
        """``agent-spawn launch --dry-run`` with the same flags: kind ``implement``, not reading
        third-party text, nothing refused and no warning (otherwise nothing is launched).

        A dry-run call that itself failed (no plan printed, or an error exit) keeps its own mapping
        (its exit, its retry class) with ``details.cause: kind_check`` added; only a call that
        printed a plan that does not describe an implement run is the permanent exit 12."""
        args = [
            "launch",
            *self._launch_flags(item, snap, files, ids),
            *self._identity(item, snap, ids),
            "--dry-run",
        ]
        result, outcome = self._call("agent-spawn", args)
        data = result.data if isinstance(result.data, dict) else {}
        planned = "agent_settings" in data
        if (
            not outcome.ok
            and outcome.error is not None
            and not (
                planned and data.get("would_refuse") is not None  # pyright: ignore[reportUnknownMemberType]
            )
        ):
            failure = Failure.from_outcome(outcome)
            failure.body["details"] = {**failure.body.get("details", {}), "cause": "kind_check"}
            failure.details = failure.body["details"]
            raise failure
        settings: Any = data.get("agent_settings")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        kind = settings.get("kind") if isinstance(settings, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if not (
            outcome.ok
            and kind == "implement"
            and data.get("reads_third_party") is False  # pyright: ignore[reportUnknownMemberType]
            and data.get("would_refuse") is None  # pyright: ignore[reportUnknownMemberType]
            and data.get("warnings") == []  # pyright: ignore[reportUnknownMemberType]
        ):
            raise Failure.own(
                12,
                "lower_failed",
                "the launch dry run does not describe an implement run",
                tool="agent-spawn",
                details={"cause": "kind_check"},
            )

    def _agent_call(
        self, args: list[str], action: str | None, snap: Snapshot, ids: Sequence[str]
    ) -> LowerResult:
        """The call that runs the agent: no lease is held and no time limit is set (the agent's
        own timeout is a flag). A launch or resume is audited; a signal stops exactly the
        sibling's process group (gateway) and the finished prompt files are removed by the
        caller."""
        attempt: Attempt | None = None
        if action is not None:
            attempt = Attempt.begin(
                self.svc.state_dir,
                actor=snap.actor,
                decision_id=list(ids),
                target=self.work_id,
                action=action,
                inputs={"work_id": self.work_id},
            )
        try:
            result = self.svc.gateway.call(
                "agent-spawn", args, attempt=attempt, check=False, timeout=None
            )
        except LowerFailure as exc:
            self._finish_attempt(attempt, "unknown" if exc.transient else "failed")
            raise
        except BaseException:
            self._finish_attempt(attempt, "unknown")  # a signal: the agent may be running
            raise
        # an agent that ran and ended in failure (14 to 18) changed things that nothing here can
        # tell: the audit result is unknown (``changed`` null), never a definite "failed"
        ran = result.exit_code in (14, 15, 16, 17, 18)
        ok = result.exit_code in (0, 13)
        self._finish_attempt(attempt, "ok" if ok else "unknown" if ran else "failed")
        return result

    @staticmethod
    def _finish_attempt(attempt: Attempt | None, result: str) -> None:
        if attempt is None or attempt.finished:
            return
        try:
            attempt.finish(result, changed=None if result == "unknown" else result == "ok")
        except StateError:
            pass  # a failed finish is a warning: the call stands

    # --- step 5: classify ---------------------------------------------------------------------

    def _restore_if_never_ran(
        self,
        item: sqlite3.Row,
        snap: Snapshot,
        ids: Sequence[str],
        agent_id: str | None,
        failure: Failure,
    ) -> None:
        if self._agent_state(item, agent_id) == "never_ran":
            self._restore(item, snap, list(ids), failure.reason or failure.code, failure)

    def _restore(
        self, item: sqlite3.Row, snap: Snapshot, ids: list[str], cause: str, failure: Failure
    ) -> None:
        """The restore flow (Restore) for an agent that never ran; the claim is released as the
        Claim release rules say for this failure."""
        _ = item
        decision = decide(
            Outcome.FAILURE_AFTER_WRITE, transient=failure.transient, retryable=failure.retryable
        )
        lease = self._lease()
        try:
            result = self.svc.restorer.restore(
                RestoreRequest(
                    work_id=self.work_id,
                    cause=cause,
                    error=failure.body,
                    release=decision.mode,
                    actor=JOB_ACTOR,
                    decision_ids=tuple(ids),
                    lease=lease,
                )
            )
        finally:
            lease.release()
        failure.body["details"] = {**failure.body.get("details", {}), "restore": result.state}
        failure.details = failure.body["details"]

    def _classify(
        self,
        item: sqlite3.Row,
        snap: Snapshot,
        ids: list[str],
        agent_id: str | None,
        result: LowerResult,
    ) -> int:
        """The outcome table (Job command), first matching row."""
        data = result.data if isinstance(result.data, dict) else None
        agent = data.get("agent") if data is not None else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        shown = self._agent_ref(agent)
        run = data.get("run") if data is not None else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        report = run.get("report") if isinstance(run, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if shown is not None:
            agent_id = shown["id"]
        code = result.exit_code
        self._store_result(shown, report, clear_answer=True)
        if code in (130, 143):  # row 8, also without any output
            self.outcome = "interrupted"
            return code
        if data is None or ("error" not in data and "agent" not in data):  # row 12
            return self._lower_row(
                item,
                snap,
                ids,
                agent_id,
                result,
                forced=Failure.own(
                    12,
                    "lower_failed",
                    "agent-spawn printed no usable result",
                    tool="agent-spawn",
                    details={"cause": "bad_output"},
                ),
            )
        if code == 0 and "agent" in data:
            return self._done(item, snap, ids, data)
        if code == 13:
            return self._escalated(item, snap, ids, data, shown, report)
        if code in (14, 16, 17, 18):
            name = OUTCOME_NAMES[code]
            self._set_attention("agent_failed", name)
            self.outcome = name
            return code
        if code == 15:
            self.outcome = "killed"
            return 15
        if code == 20 and self._third_party_reason(result) is not None:
            self._set_attention("job_failed", self._third_party_reason(result))
            self.outcome = "refused"
            return 20
        return self._lower_row(item, snap, ids, agent_id, result)

    @staticmethod
    def _third_party_reason(result: LowerResult) -> str | None:
        reason = result.failure().reason
        return reason if isinstance(reason, str) and THIRD_PARTY_RE.fullmatch(reason) else None

    @staticmethod
    def _agent_ref(agent: Any) -> dict[str, Any] | None:
        if not isinstance(agent, dict):
            return None
        agent_id = agent.get("agent_id")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        status = agent.get("status")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        attention = agent.get("needs_attention")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if not (isinstance(agent_id, str) and AGENT_ID_RE.fullmatch(agent_id)):
            return None
        if not isinstance(status, str) or not 1 <= len(status) <= 64:
            return None
        if attention is not None and not (isinstance(attention, str) and len(attention) <= 64):
            attention = None
        return {"id": agent_id, "status": status, "needs_attention": attention}

    def _store_agent(self, ref: dict[str, Any]) -> None:
        self._store_result(ref, None, clear_answer=False)

    def _store_result(self, ref: dict[str, Any] | None, report: Any, *, clear_answer: bool) -> None:
        """Store the agent id (and facts) and the report at once (step 5), and clear the stored
        answer of ``resume`` (its call has returned)."""
        fields: dict[str, Any] = {}
        if ref is not None:
            fields["agent"] = ref
        if isinstance(report, dict):
            status = report.get("status")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            summary = report.get("summary")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            if isinstance(status, str) and 1 <= len(status) <= 64:
                fields["last_report"] = {
                    "status": status,
                    "summary": summary[:UNTRUSTED_TEXT_LIMIT] if isinstance(summary, str) else "",
                }
        if clear_answer:
            fields["pending_answer"] = None
        if not fields:
            return
        lease = self._lease()
        try:
            with self.store.transaction(lease) as conn:
                workstore.update_item(conn, self.work_id, **fields)
        finally:
            lease.release()

    def _set_attention(
        self,
        reason: str,
        detail: str | None,
    ) -> None:
        lease = self._lease()
        try:
            with self.store.transaction(lease) as conn:
                try:
                    attention_store.set_attention(
                        conn,
                        self.work_id,
                        reason,
                        detail,
                        actor=JOB_ACTOR,
                        state_dir=self.svc.state_dir,
                    )
                except AttentionError:  # a detail that does not fit: the reason still shows
                    attention_store.set_attention(
                        conn,
                        self.work_id,
                        reason,
                        None,
                        actor=JOB_ACTOR,
                        state_dir=self.svc.state_dir,
                    )
        finally:
            lease.release()

    # --- the rows -----------------------------------------------------------------------------

    def _done(
        self, item: sqlite3.Row, snap: Snapshot, ids: Sequence[str], data: Mapping[str, Any]
    ) -> int:
        """Rows 1 and 2: exit 0 and a ``done`` report with a valid artifact."""
        keys = {str(item["key"]), *self._requested(item)}
        try:
            valid = validate_artifact(
                data,
                keys=keys,
                skill_marker=bundle.read_marker(),
                run_token=str(item["run_token"]),
            )
        except ArtifactError as exc:
            self._set_attention("agent_failed", exc.detail)
            self.outcome = exc.detail
            return 18
        except bundle.BundleError as exc:
            raise Failure.own(
                12,
                "lower_failed",
                "the bundled plugin is unusable",
                reason="plugin_unusable",
                details={"cause": exc.reason},
            ) from exc
        lease = self._lease()
        try:
            with self.store.transaction(lease) as conn:
                workstore.update_item(conn, self.work_id, last_artifact=valid.stored())
                for name in ("agent_failed", "agent_blocked"):
                    attention_store.clear_attention(conn, self.work_id, name)
        finally:
            lease.release()
        self.outcome = "done"
        return 0

    @staticmethod
    def _requested(item: sqlite3.Row) -> list[str]:
        try:
            raw = json.loads(item["requested_keys"] or "[]")
        except ValueError:
            return []
        return [k for k in raw if isinstance(k, str)] if isinstance(raw, list) else []  # pyright: ignore[reportUnknownVariableType]

    def _escalated(
        self,
        item: sqlite3.Row,
        snap: Snapshot,
        ids: Sequence[str],
        data: Mapping[str, Any],
        shown: dict[str, Any] | None,
        report: Any,
    ) -> int:
        """Rows 3 and 4: exit 13. A launch escalation of agent-spawn (a pending ``launch`` record)
        is the result object with ``phase: launch`` or an error envelope whose code is
        ``escalated`` or ``confirmation_required``; otherwise the agent reported blocked or
        needs-input. The detail of ``agent_blocked`` is the agent's ``needs_attention`` (``blocked``
        for a blocked report, ``escalated`` for needs-input), taken from ``report.status`` when the
        agent object does not carry it."""
        error = data.get("error")
        lower_code = error.get("code") if isinstance(error, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if data.get("phase") == "launch" or lower_code in ("escalated", "confirmation_required"):
            self._hold_launch(item, snap, ids, None)
            self.outcome = "launch_escalated"
            return 13
        code = shown["needs_attention"] if shown else None
        if code not in ("blocked", "escalated"):
            status = report.get("status") if isinstance(report, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            code = "escalated" if status == "needs-input" else "blocked"
        self._set_attention("agent_blocked", code)
        self.outcome = "blocked"
        return 13

    def _lower_row(
        self,
        item: sqlite3.Row,
        snap: Snapshot,
        ids: list[str],
        agent_id: str | None,
        result: LowerResult | None,
        *,
        forced: Failure | None = None,
    ) -> int:
        """Rows 5, 10, 11 and 12: a lower exit with no agent outcome of its own. The agent state
        decides: an agent that never ran restores the start (a veto is row 5), an agent that ran
        only gets the attention ``job_failed``, an agent whose state is unknown changes nothing
        more. The job exits with the mapped lower code."""
        if forced is not None:
            failure = forced
        else:
            assert result is not None
            outcome = map_lower(result, CallContext(subject=Subject.OTHER))
            if outcome.error is None:
                failure = Failure.own(12, "lower_failed", "agent-spawn failed", tool="agent-spawn")
            else:
                failure = Failure.from_outcome(outcome)
        lower = failure.body.get("lower_error")
        lower_details = lower.get("details") if isinstance(lower, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if isinstance(lower_details, dict) and lower_details.get("retryable") is True:  # pyright: ignore[reportUnknownMemberType]
            failure.retryable = True  # agent-spawn says so in ``details.retryable``
        state = self._agent_state(item, agent_id)
        if state == "never_ran":
            self._restore(item, snap, ids, failure.reason or failure.code, failure)
        else:
            reason = failure.reason or failure.code
            self._set_attention("job_failed", reason if isinstance(reason, str) else None)
        raise failure


class ForegroundJob:
    """The ``ForegroundRunner`` of a start without jobsctl: the job command, run in this process.
    It takes the ticket lease only inside the job command and is never called with one held."""

    def __init__(self, services: Services, *, environ: Mapping[str, str] | None = None) -> None:
        self.svc = services
        self.environ = environ

    def run(self, work_id: str) -> int:
        environ = dict(os.environ if self.environ is None else self.environ)
        environ.pop(OWN_JOB_ENV, None)  # a foreground run has no job id (it must not borrow one)
        return JobCommand(self.svc, work_id, environ=environ).run()


__all__ = [
    "ForegroundJob",
    "JobCommand",
    "Snapshot",
    "agent_env_names",
    "parse_snapshot",
]
