"""The phase scope table (docs/interface.md, Phase scope): the one source of truth.

Every text that says "Active phases" refers to ``ACTIVE``; no other module keeps its own list of
active phases. ``covers`` answers which sync step looks at an item. Pure: no I/O.

A phase this table does not know (a newer store) is covered by no step, and an unknown step is a
bug (``ValueError``).
"""

from __future__ import annotations

from typing import Final

# Closed set of work item phases (schemas/defs.json `phase`, docs/interface.md Work item).
PHASES: Final = (
    "pending",
    "applying",
    "starting",
    "working",
    "in_review",
    "merged",
    "stopped",
    "failed",
)

ACTIVE: Final = frozenset({"pending", "starting", "working", "in_review"})
TRANSIENT: Final = frozenset({"applying"})
FINISHED: Final = frozenset({"merged", "stopped", "failed"})

# Sync steps and rules, in the order of the table in docs/interface.md.
STEPS: Final = (
    "expiry",
    "repair",
    "claims_renew",
    "claims_release",
    "agents",
    "jobs",
    "discovery_read",
    "stale_flags",
    "rules",
    "cleanup",
)


def is_active(phase: str) -> bool:
    """Whether ``phase`` is an Active phase."""
    return phase in ACTIVE


def covers(
    step: str,
    phase: str,
    *,
    claim_held: bool = False,
    pending_open: bool = False,
    job_ref: bool = False,
    cleanup_outstanding: bool = False,
) -> bool:
    """Whether sync ``step`` covers an item in ``phase``.

    The flags are the item's facts that the table names: ``claim_held`` is ``cleanup.claim:
    held``, ``pending_open`` an open pending record, ``job_ref`` a stored job id or foreground
    marker, ``cleanup_outstanding`` unfinished cleanup. The time and lease conditions of the
    claim release (older than ``claim.orphan_after``, lease not held) and the orphan sweep of
    claims without an item belong to the caller.
    """
    if step not in STEPS:
        raise ValueError(f"unknown sync step {step!r}")
    if phase not in PHASES:
        return False
    active = phase in ACTIVE
    if step == "expiry":
        return pending_open
    if step == "repair":
        return phase == "applying"
    if step == "claims_renew":
        return claim_held and (active or phase == "merged")
    if step == "claims_release":
        return claim_held and phase in ("stopped", "failed")
    if step == "agents":
        return active
    if step == "jobs":
        return active and job_ref
    if step == "discovery_read":
        return active or (phase == "merged" and cleanup_outstanding) or phase == "stopped"
    if step in ("stale_flags", "rules"):
        return active
    return phase == "merged"  # cleanup
