"""The ``launch`` pending record: how it ends (docs/interface.md, Pending confirmations).

A record of action ``launch`` is created by the job command when a ``pre-launch`` hook (or
agent-spawn's own launch hook) escalated; jobsctl holds the job (it exited 13). ``reject`` and
expiry cancel the job (``jobsctl cancel <id>``) and run the restore flow when the agent never ran
(the start is undone, the claim is released plainly); when the agent ran they only cancel the job
and clear ``job_held``. ``confirm`` continues the held job with ``jobsctl retry <id> --attempt N``.
Every function here holds the ticket lease of the work item (the caller took it) and never waits
on a sibling longer than one call.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from . import attention_store, workstore
from .adoption import agent_state
from .audit import Attempt
from .claims import Outcome, decide
from .exits import CallContext, Subject, map_lower
from .gateway import LowerFailure
from .leases import Lease
from .pending import CLOSE_ACTIONS, PendingEnv
from .restore import JOB_ID_RE
from .start import Failure
from .startseams import RestoreRequest
from .statedir import StateError

JOB_ACTOR = "auto:ticket-work"
# the phases in which a job holds a launch record (the job command's own phases): confirm, reject
# and expiry accept all three, and only ``starting`` can still be undone by the restore flow
LAUNCH_PHASES = ("starting", "working", "in_review")


def ready(env: PendingEnv) -> bool:
    """Whether ``env`` carries what ending a launch record needs (a gateway, a restorer and the
    configuration); a caller built without them leaves the record open."""
    return env.gateway is not None and env.restorer is not None


def _stored_job(item: sqlite3.Row) -> dict[str, Any]:
    try:
        stored = json.loads(item["job"]) if item["job"] else None
    except ValueError:
        stored = None
    return stored if isinstance(stored, dict) else {}  # pyright: ignore[reportUnknownVariableType]


def _ids(env: PendingEnv) -> list[str]:
    return list(env.decision_ids)


def cancel_job(env: PendingEnv, attempt: Attempt, item: sqlite3.Row) -> None:
    """``jobsctl cancel <id>`` for the stored queue job (a foreground run has none). A job that is
    gone (exit 10) counts as canceled; any other failure raises ``Failure`` and the record stays
    open."""
    assert env.gateway is not None
    stored = _stored_job(item)
    job_id = stored.get("id")
    if stored.get("foreground") is True or not isinstance(job_id, str):
        return
    if JOB_ID_RE.fullmatch(job_id) is None:
        raise StateError("state_corrupt", "the stored job id is malformed")
    args = ["cancel", job_id, "--actor", env.actor, *(f"--decision-id={d}" for d in _ids(env))]
    args.append("--json")
    try:
        result = env.gateway.call("jobsctl", args, attempt=attempt, check=False)
    except LowerFailure as exc:
        raise Failure.from_lower(exc) from exc
    if result.exit_code == 10:
        return
    outcome = map_lower(result, CallContext(subject=Subject.STORED_JOB))
    data = result.data if isinstance(result.data, dict) else {}
    refused = data.get("refused")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    if not outcome.ok:
        raise Failure.from_outcome(outcome)
    if isinstance(refused, list) and refused:  # pyright: ignore[reportUnknownArgumentType]
        raise Failure.own(
            20,
            "refused",
            "the held job could not be canceled",
            reason="live",
            tool="jobsctl",
        )


def end_launch(env: PendingEnv, lease: Lease, row: sqlite3.Row, *, status: str) -> bool:
    """End an open ``launch`` record as ``rejected`` or ``expired`` (the caller holds the lease).
    Returns whether the claim was released (the restore flow does it). A failure to cancel the job
    raises ``Failure`` and leaves the record open for the next call."""
    assert env.gateway is not None and env.restorer is not None
    conn = env.store.conn
    pending_id, work_id = str(row["id"]), str(row["work_id"])
    item = workstore.load_item(conn, work_id)
    attempt = Attempt.begin(
        env.state_dir,
        actor=env.actor,
        decision_id=_ids(env),
        target=work_id,
        action=CLOSE_ACTIONS[status],
        inputs={"work_id": work_id, "pending_id": pending_id},
    )
    released = False
    try:
        if item is not None and item["phase"] in LAUNCH_PHASES:
            cancel_job(env, attempt, item)
            released = _restore_or_clear(env, lease, item, status)
        stamp = workstore.now_ts()
        with env.store.transaction(lease) as txn:
            workstore.update_pending(
                txn,
                pending_id,
                status=status,
                resolved=stamp,
                details=workstore.pending_details(txn, pending_id),
            )
    except BaseException:
        _finish(attempt, "failed", False)
        raise
    _finish(attempt, "ok", True)
    return released


def _restore_or_clear(env: PendingEnv, lease: Lease, item: sqlite3.Row, status: str) -> bool:
    """The agent never ran and the item is ``starting``: the restore flow (the cancel was a
    human's or the expiry's, so the claim is released plainly). Otherwise (the agent ran, or the
    item is already ``working`` or ``in_review``): only ``job_held`` is cleared."""
    assert env.gateway is not None and env.restorer is not None
    work_id = str(item["id"])
    stored = _stored_agent(item)
    if item["phase"] == "starting" and agent_state(env.gateway, item, stored) == "never_ran":
        decision = decide(Outcome.FAILURE_AFTER_WRITE, human_canceled=True)
        reason = "launch_rejected" if status == "rejected" else "launch_expired"
        result = env.restorer.restore(
            RestoreRequest(
                work_id=work_id,
                cause=reason,
                error={"code": "refused", "reason": reason, "details": {}},
                release=decision.mode,
                actor=JOB_ACTOR,
                decision_ids=tuple(_ids(env)),
                lease=lease,
            )
        )
        return result.claim_released
    with env.store.transaction(lease) as txn:
        attention_store.clear_attention(txn, work_id, "job_held")
    return False


def _stored_agent(item: sqlite3.Row) -> str | None:
    try:
        stored = json.loads(item["agent"]) if item["agent"] else None
    except ValueError:
        return None
    value = stored.get("id") if isinstance(stored, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    return value if isinstance(value, str) else None


def retry_held_job(
    env: PendingEnv, lease: Lease, row: sqlite3.Row, item: sqlite3.Row
) -> dict[str, Any]:
    """Continue the held job: the record becomes ``confirmed`` first (the job it starts skips the
    ``pre-launch`` hook that escalated, once), then ``jobsctl retry <id> --attempt N`` with ``N``
    the ``attempt`` of ``jobsctl show``. A failed retry opens the record again. Returns the job
    object shown in the confirm result."""
    assert env.gateway is not None
    stored = _stored_job(item)
    job_id = stored.get("id")
    if not isinstance(job_id, str) or JOB_ID_RE.fullmatch(job_id) is None:
        raise Failure.own(
            20,
            "refused",
            "the item has no held queue job to continue",
            reason="not_pending",
            details={"phase": str(item["phase"])},
        )
    try:
        shown = env.gateway.call("jobsctl", ["show", job_id, "--json"], check=False)
    except LowerFailure as exc:
        raise Failure.from_lower(exc) from exc
    outcome = map_lower(shown, CallContext(subject=Subject.STORED_JOB))
    job = shown.data if isinstance(shown.data, dict) else {}
    attempt_no = job.get("attempt")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    if not outcome.ok:
        raise Failure.from_outcome(outcome)
    if (
        job.get("status") != "held"
        or not isinstance(attempt_no, int)
        or isinstance(attempt_no, bool)
    ):  # pyright: ignore[reportUnknownMemberType]
        raise Failure.own(
            20,
            "refused",
            "the job is not held any more",
            reason="not_pending",
            details={"job_status": str(job.get("status"))[:64]},  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
        )
    pending_id = str(row["id"])
    stamp = workstore.now_ts()
    # A crash between marking the record ``confirmed`` here and ``jobsctl retry`` below leaves a
    # confirmed record and a held job: ``repair.Repair`` (the Repair step of ``sync``) retries that
    # job at the recorded attempt. A retry that failed with an unknown outcome opens the record
    # again (below), so a later confirm may retry a job that was in fact retried: jobsctl answers a
    # retry of an attempt the job has moved past with exit 0 and ``changed: false`` (and refuses an
    # attempt above the job's own, ``attempt_mismatch``), so the worst case is a no-op retry, never
    # a second run of the same attempt.
    with env.store.transaction(lease) as txn:
        workstore.update_pending(
            txn,
            pending_id,
            status="confirmed",
            resolved=stamp,
            details={**workstore.pending_details(txn, pending_id), "attempt": attempt_no},
        )
    audit = Attempt.begin(
        env.state_dir,
        actor=env.actor,
        decision_id=_ids(env),
        target=str(item["id"]),
        action="pending_confirm",
        inputs={"work_id": str(item["id"]), "pending_id": pending_id},
    )
    args = ["retry", job_id, "--attempt", str(attempt_no), "--actor", env.actor]
    args += [f"--decision-id={d}" for d in _ids(env)] + ["--json"]
    try:
        result = env.gateway.call("jobsctl", args, attempt=audit, check=False)
        retried = map_lower(result, CallContext(subject=Subject.STORED_JOB))
        if not retried.ok:
            raise Failure.from_outcome(retried)
    except BaseException as exc:
        _finish(audit, "unknown" if isinstance(exc, LowerFailure) else "failed", None)
        with env.store.transaction(lease) as txn:
            workstore.update_pending(txn, pending_id, status="open", resolved=None)
        if isinstance(exc, LowerFailure):
            raise Failure.from_lower(exc) from exc
        raise
    _finish(audit, "ok", True)
    with env.store.transaction(lease) as txn:
        attention_store.clear_attention(txn, str(item["id"]), "job_held")
    return {"id": job_id, "status": "queued", "foreground": False}


def _finish(attempt: Attempt, result: str, changed: bool | None) -> None:
    try:
        attempt.finish(result, changed=None if result == "unknown" else bool(changed))
    except StateError:
        pass  # a failed finish is a warning: the change stands


def reject_lost_claim(env: PendingEnv, lease: Lease, row: sqlite3.Row, item: sqlite3.Row) -> None:
    """After a dialog "yes" the claim cannot be had again (``claim_lost``): the record is rejected
    (``details.rejected_by: confirm_recheck``), the held job is canceled so that nothing runs
    against a claim that is not ours, and nothing is released (it is not ours). The item stays
    ``starting``: a canceled job of an agent that never ran is restored by the Jobs step of
    ``sync`` (#33), and the claim sweep names ``claim_lost``."""
    pending_id, work_id = str(row["id"]), str(row["work_id"])
    attempt = Attempt.begin(
        env.state_dir,
        actor=env.actor,
        decision_id=_ids(env),
        target=work_id,
        action="pending_reject",
        inputs={"work_id": work_id, "pending_id": pending_id},
    )
    try:
        cancel_job(env, attempt, item)
        with env.store.transaction(lease) as txn:
            workstore.update_pending(
                txn,
                pending_id,
                status="rejected",
                resolved=workstore.now_ts(),
                details={
                    **workstore.pending_details(txn, pending_id),
                    "rejected_by": "confirm_recheck",
                    "reason": "claim_lost",
                },
            )
    except BaseException:
        _finish(attempt, "failed", False)
        raise
    _finish(attempt, "ok", True)
