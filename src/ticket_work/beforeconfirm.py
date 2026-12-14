"""ticketctl's ``before_confirm`` gate (docs/interface.md, Before-confirm gate).

Before ticket-work asks a person (Confirmation matrix row 7) or records a pending record because
nobody can be asked (rows 5 and 8), it asks ticketctl's ``pre-`` hooks for their answer with
``ticketctl <write> --dry-run --run-hooks``. The answer is advisory: nothing is written, the
dialog may still be declined, and the real write runs its own hooks again.

``check`` returns ``None`` (every hook passed) or a ``GateStop``: a veto (exit 11), an escalation
(exit 13 ``escalated``) or a failure. Every other answer is a failure, so the gate fails closed.
This module does not import the commands that use it: they turn a ``GateStop`` into their own
failure type.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal, Protocol

from .exits import HOOK_NAMES, CallContext, Subject, map_lower
from .gateway import Gateway, LowerFailure
from .hooks import DECISION_ID_RE, MAX_DECISION_IDS
from .sanitize import sanitize_text
from .startseams import ConfirmRequest, matrix_row

# The rows of the Confirmation matrix that end in a question or a pending record.
GATED_ROWS: Final = (5, 7, 8)
STDERR_LIMIT: Final = 4096
MINIMUM_TICKETCTL: Final = "0.39.0"  # ``--dry-run --run-hooks``


class _Plan(Protocol):
    @property
    def sha256(self) -> str: ...


class GateWrite(Protocol):
    """What the gate needs of a planned write (``start.Write`` is one)."""

    @property
    def args(self) -> Sequence[str]: ...

    @property
    def plan(self) -> _Plan: ...


@dataclass(frozen=True)
class GateStop:
    """``kind``: ``veto``, ``escalate`` or ``fail``. ``body`` is the whole error envelope body
    and ``exit_code`` ticket-work's exit for it."""

    kind: Literal["veto", "escalate", "fail"]
    exit_code: int
    body: Mapping[str, Any]
    transient: bool = False
    retryable: bool = False


def is_gated(request: ConfirmRequest) -> bool:
    """Whether ``request`` ends in a question or a pending record (rows 5, 7 and 8)."""
    return matrix_row(request) in GATED_ROWS


def _body(
    code: str,
    message: str,
    *,
    reason: str | None = None,
    details: Mapping[str, Any] | None = None,
    lower_code: str | None = None,
    lower_error: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "code": code,
        "message": message,
        "reason": reason,
        "details": dict(details or {}),
        "tool": "ticketctl",
        "lower_code": lower_code,
        "lower_error": lower_error,
        "hook": None,
        "hook_stderr": None,
        "decision_ids": [],
    }


def _ids(error: Mapping[str, Any] | None) -> list[str]:
    """The decision ids a ticketctl error returned: valid ones only, at most 16."""
    details = error.get("details") if error is not None else None
    raw = details.get("decision_ids") if isinstance(details, dict) else None  # pyright: ignore[reportUnknownMemberType]
    out: list[str] = []
    if isinstance(raw, list):
        for value in raw:  # pyright: ignore[reportUnknownVariableType]
            if isinstance(value, str) and DECISION_ID_RE.fullmatch(value) and value not in out:
                out.append(value)
    return out[:MAX_DECISION_IDS]


def check(
    gateway: Gateway,
    writes: Sequence[GateWrite],
    *,
    actor: str,
    decision_ids: list[str],
) -> GateStop | None:
    """Ask ticketctl's hooks about each planned write, in order; the first stop ends the check.
    Decision ids a vetoing or escalating hook returned are added to ``decision_ids`` (in place)."""
    for write in writes:
        args = [
            *write.args,
            "--actor",
            actor,
            *[f"--decision-id={d}" for d in decision_ids],
            "--dry-run",
            "--run-hooks",
            "--json",
        ]
        try:
            result = gateway.call("ticketctl", args, attempt=None, check=False)
        except LowerFailure as exc:  # a timeout, a missing tool: nobody was asked, nothing is known
            body: dict[str, Any] = exc.envelope()["error"]
            return GateStop("fail", exc.exit_code, body, transient=exc.transient)
        code = result.exit_code
        if code == 0:
            data = result.data
            sha = data.get("plan_sha256") if isinstance(data, dict) else None  # pyright: ignore[reportUnknownMemberType]
            if sha != write.plan.sha256:  # not the plan the person would be shown
                return GateStop(
                    "fail",
                    20,
                    _body(
                        "refused",
                        "the plan changed while the hooks were asked",
                        reason="stale_ticket",
                    ),
                )
            continue
        lower = result.failure()
        if code == 2:  # a ticketctl that does not know the flag
            return GateStop(
                "fail",
                12,
                _body(
                    "tool_too_old",
                    f"ticketctl does not accept --dry-run --run-hooks; upgrade to "
                    f"{MINIMUM_TICKETCTL} or later",
                    details={"minimum": MINIMUM_TICKETCTL},
                    lower_code=lower.lower_code,
                ),
            )
        outcome = map_lower(result, CallContext(subject=Subject.NAMED))
        if code == 11 and outcome.error is not None:
            ids = _ids(lower.lower_error)
            for value in ids:
                if value not in decision_ids and len(decision_ids) < MAX_DECISION_IDS:
                    decision_ids.append(value)
            body = dict(outcome.error)
            hook = body.get("hook")
            body["hook"] = hook if isinstance(hook, str) and hook in HOOK_NAMES else None
            stderr = body.get("hook_stderr")
            body["hook_stderr"] = (
                sanitize_text(stderr, limit=STDERR_LIMIT) if isinstance(stderr, str) else None
            )
            body["decision_ids"] = list(decision_ids)
            return GateStop("veto", 11, body)
        if code == 13 and lower.lower_code == "escalated":
            for value in _ids(lower.lower_error):
                if value not in decision_ids and len(decision_ids) < MAX_DECISION_IDS:
                    decision_ids.append(value)
            return GateStop(
                "escalate",
                13,
                _body("refused", "a hook of ticketctl escalated the plan"),
            )
        if code in (1, 12, 20, 21, 22) and outcome.error is not None:
            lower_error = outcome.error.get("lower_error")
            retryable = isinstance(lower_error, dict) and lower_error.get("retryable") is True  # pyright: ignore[reportUnknownMemberType]
            return GateStop(
                "fail",
                outcome.exit_code,
                dict(outcome.error),
                transient=outcome.transient,
                retryable=retryable,
            )
        return GateStop(  # anything else (an exit 13 that is no escalation, an exit 10, ...)
            "fail",
            12,
            _body(
                "lower_failed",
                "ticketctl gave an answer the hook check does not know",
                details={"cause": "unrecognized_gate_outcome", "lower_exit": code},
                lower_code=lower.lower_code,
            ),
        )
    return None
