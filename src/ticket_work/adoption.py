"""Agent adoption (docs/interface.md, Agent adoption): how a work item with no stored agent id finds
the agent a crashed job may have launched.

``adopt`` returns ``adopted <id>``, ``none`` or ``unknown``; it only reads (``agent-spawn list``,
``wtctl show``) and never stores anything. The job command (#30) runs it before every launch; the
other callers (``sync``, ``stop``, ``resume``: #31, #32) use the same function. Everything the
siblings print is untrusted: only plain strings and booleans are read, and a value that does not
fit the grammar is a non-candidate (never a failure that hides a second agent).
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from .exits import CallContext, Subject, map_lower
from .gateway import Gateway, LowerFailure
from .keys import is_key
from .restore import JOB_ID_RE

AGENT_ID_RE: Final = re.compile(r"ag-[a-z2-7]{8}")
RECORD_ID_RE: Final = re.compile(r"wt-[a-z2-7]{8}")
MAX_CANDIDATES: Final = 64


@dataclass(frozen=True)
class Adoption:
    """``result``: ``adopted`` (``agent_id`` is set), ``none`` or ``unknown``. ``ambiguous`` is
    set when several candidates were accepted (the caller sets the attention ``agent_missing``,
    detail ``ambiguous``)."""

    result: str
    agent_id: str | None = None
    ambiguous: bool = False


def _moment(value: object) -> datetime | None:
    """An ISO timestamp with a time zone; anything else (also a naive one, which cannot be
    compared with the zoned run start) is ``None``."""
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def _keys_of(item: sqlite3.Row) -> list[str]:
    found: list[str] = []
    try:
        requested = json.loads(item["requested_keys"] or "[]")
    except ValueError:
        requested = []
    for key in [item["key"], *(requested if isinstance(requested, list) else [])]:  # pyright: ignore[reportUnknownVariableType]
        if is_key(key) and key not in found:
            found.append(key)
    return found


def _job_id_of(item: sqlite3.Row) -> str | None:
    try:
        job = json.loads(item["job"]) if item["job"] else None
    except ValueError:
        return None
    value = job.get("id") if isinstance(job, dict) else None  # pyright: ignore[reportUnknownMemberType]
    return value if isinstance(value, str) and JOB_ID_RE.fullmatch(value) else None


def adopt(gateway: Gateway, item: sqlite3.Row) -> Adoption:
    """Run the adoption procedure for ``item`` (a ``work_items`` row)."""
    keys = _keys_of(item)
    job_id = _job_id_of(item)
    started = _moment(item["run_started_at"])
    if not keys or started is None:
        return Adoption("unknown")
    accepted: list[str] = []
    branches: dict[str, str | None] = {}  # wtctl show, at most once per record per run
    complete = True
    for key in keys:
        queries = ([f"job={job_id}"] if job_id else []) + [None]
        for extra in queries:
            labels = [f"ticket={key}", "owner=ticket-work"] + ([extra] if extra else [])
            agents = _list(gateway, labels)
            if agents is None:
                return Adoption("unknown")
            found = _accept(gateway, item, started, agents, branches, labels)
            if found is None:
                complete = False
                continue
            for agent_id in found:
                if agent_id not in accepted:
                    accepted.append(agent_id)
            if accepted:
                break  # the narrower query found one: the unlabeled retry is for an empty answer
    if len(accepted) > 1:
        return Adoption("unknown", ambiguous=True)
    if len(accepted) == 1:
        return Adoption("adopted", accepted[0])
    if not complete:
        return Adoption("unknown")
    # ``agent-spawn list`` leaves torn-down agents out unless a status is given: a torn-down
    # agent of this run would look like no agent, and ``none`` licenses a restore
    for key in keys:
        labels = [f"ticket={key}", "owner=ticket-work"]
        agents = _list(gateway, labels, status="torn_down")
        if agents is None:
            return Adoption("unknown")
        found = _accept(gateway, item, started, agents, branches, labels)
        if found is None or found:
            return Adoption("unknown")
    return Adoption("none")


def _list(gateway: Gateway, labels: list[str], status: str | None = None) -> list[Any] | None:
    """The first ``MAX_CANDIDATES`` agents of one ``agent-spawn list``, or ``None`` when the call
    failed or printed something else (the caller then cannot decide)."""
    args = ["list"]
    for label in labels:
        args += ["--label", label]
    if status is not None:
        args += ["--status", status]
    args.append("--json")
    try:
        result = gateway.call("agent-spawn", args, check=False)
    except LowerFailure:
        return None
    if not map_lower(result, CallContext(subject=Subject.OTHER)).ok:
        return None
    data = result.data
    agents = data.get("agents") if isinstance(data, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    if not isinstance(agents, list):
        return None
    return agents[:MAX_CANDIDATES]  # pyright: ignore[reportUnknownVariableType]


def _accept(
    gateway: Gateway,
    item: sqlite3.Row,
    started: datetime,
    agents: list[Any],
    branches: dict[str, str | None],
    required: list[str],
) -> list[str] | None:
    """The accepted candidates of one answer, or ``None`` when a wtctl read failed or a candidate
    with our labels cannot be judged (so the absence of a candidate proves nothing). A candidate
    must itself carry every label of the query (verbatim, as whole ``key=value`` strings): the
    lookup only finds candidates, and a lookalike from another store (a label that merely contains
    ours, another job's label) is not one."""
    out: list[str] = []
    readable = True
    for agent in agents:
        if not isinstance(agent, Mapping):
            continue
        entry: Mapping[str, Any] = agent  # pyright: ignore[reportUnknownVariableType]
        agent_id = entry.get("agent_id")
        created = _moment(entry.get("created"))
        if not (isinstance(agent_id, str) and AGENT_ID_RE.fullmatch(agent_id)):
            continue
        if entry.get("kind") != "implement" or entry.get("repo") != item["repo"]:
            continue
        if not _carries(entry.get("labels"), required):
            continue
        # a candidate that carries our labels but cannot be judged may be this run's agent: the
        # absence of an agent is then not proven (never skipped to ``none``)
        if created is None:
            readable = False
            continue
        if created < started:
            continue
        worktree = entry.get("worktree")
        record = worktree.get("record_id") if isinstance(worktree, Mapping) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if not (isinstance(record, str) and RECORD_ID_RE.fullmatch(record)):
            readable = False
            continue
        if record not in branches:
            branches[record] = _branch_of(gateway, record)
        branch = branches[record]
        if branch is None:
            readable = False
        elif branch == item["branch"]:
            out.append(agent_id)
    return out if readable else None


def _carries(labels: object, required: list[str]) -> bool:
    return isinstance(labels, list) and all(label in labels for label in required)  # pyright: ignore[reportUnknownVariableType]


def _branch_of(gateway: Gateway, record: str) -> str | None:
    try:
        result = gateway.call("wtctl", ["show", record, "--json"], check=False)
    except LowerFailure:
        return None
    if result.exit_code != 0 or not isinstance(result.data, dict):
        return None
    branch = result.data.get("branch")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    return branch if isinstance(branch, str) else None


# `escalated` also marks a needs-input park. That case is safe only because it always has a
# non-launch run and `runs` is checked first in agent_state, so keep that order.
LAUNCH_PARK_REASONS: Final = ("launch_failed", "vetoed", "escalated")


def agent_state(gateway: Gateway, item: sqlite3.Row, agent_id: str | None) -> str:
    """The agent state the restore flow needs (Restore, condition (a)): ``never_ran``, ``ran`` or
    ``unknown`` (no restore may rely on it).

    ``never_ran`` is proven only when adoption found no agent, or when ``agent-spawn show`` reports
    an agent that is ``parked``, has no session (``csession_id`` null), parked for a launch-phase
    reason and has no run, or only runs whose outcome is a launch-phase outcome. A run that is
    still open (null outcome), a missing ``runs`` list, an agent that is ``launching`` or
    ``live`` and any failed read are ``unknown``. A run that left the launch phase is ``ran``."""
    if agent_id is None:
        found = adopt(gateway, item)
        if found.result == "none":
            return "never_ran"
        if found.result != "adopted" or found.agent_id is None:
            return "unknown"
        agent_id = found.agent_id
    try:
        result = gateway.call("agent-spawn", ["show", agent_id, "--json"], check=False)
    except LowerFailure:
        return "unknown"
    outcome = map_lower(result, CallContext(subject=Subject.STORED_AGENT))
    data = result.data if isinstance(result.data, dict) else None
    runs = data.get("runs") if data is not None else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    if not outcome.ok or data is None or not isinstance(runs, list):
        return "unknown"
    open_run = False
    for run in runs:  # pyright: ignore[reportUnknownVariableType]
        done = run.get("outcome") if isinstance(run, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if not isinstance(done, dict):
            open_run = True
        elif done.get("phase") != "launch":  # pyright: ignore[reportUnknownMemberType]
            return "ran"
    agent: Any = data.get("agent")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    if open_run or not isinstance(agent, dict):
        return "unknown"
    if (
        agent.get("status") != "parked"  # pyright: ignore[reportUnknownMemberType]
        or agent.get("csession_id") is not None  # pyright: ignore[reportUnknownMemberType]
        or agent.get("park_reason") not in LAUNCH_PARK_REASONS  # pyright: ignore[reportUnknownMemberType]
    ):
        return "unknown"
    return "never_ran"
