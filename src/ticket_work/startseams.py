"""The seams of the start order: what ``start`` asks of code that later issues own.

Each seam is a small protocol with a documented contract and a default that is safe (it never
guesses a decision a later issue owns):

``ConfirmationPolicy`` (#25)
    Decides Start order step 8 from the Confirmation matrix. ``decide`` returns ``PROCEED``,
    ``DECLINED`` (the human answered no at ticket-work's own dialog) or ``PENDING`` (record a
    pending start). The default ``BasicConfirmation`` implements the rows that need no dialog
    (an empty plan, ``confirm: auto``, an enforced gate, an ``auto:`` actor, ``--yes``) and, when
    no dialog is installed, answers ``PENDING`` for a human at a terminal: a pending start can be
    confirmed later, so nothing is applied unasked. ``confirm.TtyConfirmation`` is the real policy
    with the dialog of row 7 (``ConfirmRequest`` carries every fact the dialog shows).

``Restorer`` (#27)
    The restore flow (Restore). ``start`` calls it when a failure happens after a ticket write
    landed (Apply outcomes, last row; ``outcome_unknown`` or ``partial`` unresolved; a job-key
    clash; a failed ``jobsctl add``). The caller holds the ticket lease; the restorer reads the
    live ticket, undoes by live values, releases the claim in ``request.release`` mode, sets the
    item to ``failed`` and fires ``post-start-failed``. The default ``DeferredRestore`` does
    nothing: the item stays in phase ``applying`` with its claim held and complete write-ahead
    data (``previous``, ``intent``, ``started_status``), which the Repair step of ``sync`` (#31)
    restores once the lease is dead and ``claim.orphan_after`` has passed. ``new_services`` installs
    ``restore.StoreRestorer`` instead; the default stays for a ``Services`` built by hand.

``ForegroundRunner`` (#29)
    The foreground path of a human start without jobsctl (Start order step 11): called after the
    item is stored in phase ``starting`` with its foreground marker and the lease released; it
    runs the job command in the foreground and returns the job's exit code. There is no default:
    without a runner a start with ``jobs.enabled: false`` refuses before anything is changed
    (exit 1 ``not_implemented``, a ``Services`` built by hand). The CLI installs
    ``job.ForegroundJob``, which runs ``job.JobCommand`` in the process of ``start``.
"""

from __future__ import annotations

import enum
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from .claims import ReleaseMode
from .leases import Lease

# --- confirmation (#25) -------------------------------------------------------------------------


class Verdict(enum.Enum):
    PROCEED = "proceed"
    DECLINED = "declined"
    PENDING = "pending"


@dataclass(frozen=True)
class ConfirmRequest:
    """The facts of one decision, for the matrix and the dialog of row 7. ``title`` and the
    reporter's ``display_name`` are untrusted (sanitize before showing); everything else is a
    key, an id or an enum. ``rule_confirm`` is ``ask`` or ``auto`` (``never`` is a config error
    for ``started``)."""

    work_id: str
    key: str
    title: str
    actor: str
    human: bool
    tty: bool
    yes: bool
    rule_confirm: str
    gate_allows: bool
    empty_plan: bool
    queue_full: bool
    repo: str
    branch: str
    base: str
    mode: str
    sandbox: str
    setting_sources: Sequence[str]
    reporter_account_id: str | None
    reporter_display_name: str | None
    reporter_trusted: bool
    changes: Sequence[Mapping[str, Any]] = field(default=())


class ConfirmationPolicy(Protocol):
    def decide(self, request: ConfirmRequest) -> Verdict: ...


def matrix_row(request: ConfirmRequest) -> int:
    """The number of the first row of the Confirmation matrix that matches ``request``: 1 an empty
    plan, 3 a rule that is ``auto``, 4 an enforced gate, 5 an ``auto:`` actor, 6 ``--yes``, 7 a
    human at a terminal (the dialog), 8 anything else (a pending record). Row 2 (``never``) is not
    a rule of ``started``: it is a config error at load, so it is refused here too."""
    if request.rule_confirm == "never":
        raise ValueError("rule confirm 'never' is not valid for a start")
    if request.empty_plan:
        return 1
    if request.rule_confirm == "auto":
        return 3
    if request.gate_allows:
        return 4
    if not request.human:
        return 5
    if request.yes:
        return 6
    if request.tty:
        return 7
    return 8


class BasicConfirmation:
    """The matrix with a caller-supplied dialog (``confirm.TtyConfirmation`` is the real policy).

    ``dialog`` returns True for a yes, False for a no; when it is ``None`` a human at a terminal
    without ``--yes`` gets a pending start (the matrix's row 8 outcome) instead of a dialog."""

    def __init__(self, dialog: Callable[[ConfirmRequest], bool] | None = None) -> None:
        self.dialog = dialog

    def decide(self, request: ConfirmRequest) -> Verdict:
        row = matrix_row(request)
        if row in (1, 3, 4, 6):
            return Verdict.PROCEED
        if row == 7 and self.dialog is not None:
            return Verdict.PROCEED if self.dialog(request) else Verdict.DECLINED
        return Verdict.PENDING  # rows 5 and 8, and row 7 without a dialog


# --- restore (#27) ------------------------------------------------------------------------------


@dataclass(frozen=True)
class RestoreRequest:
    """Why and how to restore. ``cause`` is one of ``apply_failed`` (a write after a landed one
    failed in a way that is not a sprint failure), ``outcome_unknown``, ``partial``,
    ``job_key_taken``, ``enqueue_failed``, or ``repair`` (the Repair step found a crashed start;
    its ``error`` is ``{}``). ``error`` is the error envelope body of the failure
    that triggered it (it is re-raised to the caller afterwards). ``release`` is the mode the
    Claim release rules give for this failure (``--failed``, or plain when the lower error is
    transient or retryable)."""

    work_id: str
    cause: str
    error: Mapping[str, Any]
    release: ReleaseMode
    actor: str
    decision_ids: Sequence[str]
    # the ticket lease of ``work_id`` that the caller holds (the real restorer refuses without it)
    lease: Lease | None = None


@dataclass(frozen=True)
class RestoreResult:
    """``state``: ``done`` (restored; the item is ``failed``), ``failed`` (could not undo a step;
    ``restore_failed`` is set) or ``deferred`` (nothing was released or finished; the Repair step
    will). ``codes`` are the ``restore_failed`` codes of a ``failed`` result; ``claim_released``
    is False when the claim release itself failed (the claim sweep retries it)."""

    state: str
    codes: tuple[str, ...] = ()
    claim_released: bool = True


class Restorer(Protocol):
    def restore(self, request: RestoreRequest) -> RestoreResult: ...


class DeferredRestore:
    """The default restorer: leaves everything to the Repair step of ``sync``."""

    def restore(self, request: RestoreRequest) -> RestoreResult:
        return RestoreResult("deferred")


# --- the foreground path (#29) ------------------------------------------------------------------


class ForegroundRunner(Protocol):
    def run(self, work_id: str) -> int:
        """Run the job command of ``work_id`` in the foreground; return its exit code."""
        ...
