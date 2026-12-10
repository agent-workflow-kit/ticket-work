"""The lower-exit mapping table (docs/interface.md, Lower tool exits): the one source of truth.

``map_lower`` turns the raw ``LowerResult`` of a sibling call (gateway ``check=False`` or
``ok_exits``) into a ``LowerOutcome``: ticket-work's exit, error envelope, retry class and
attention. Pure: no I/O. The lower output is untrusted: the error object comes from the
gateway's cleaned ``failure()``, and every other text echoed here is a fixed string, a closed
name or a sanitized, bounded value, so a hostile envelope can never break ours.

Rows owned elsewhere are returned as kinds, not resolved: exit 12 ``partial`` and
``outcome_unknown`` (retry class ``per_outcome``, Apply outcomes), exit 13 (``needs_human``, a
pending record), and the job exits 14 to 18, 130 and 143 (``job_outcome``, Job command).
"""

from __future__ import annotations

import enum
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from .gateway import PASS_THROUGH_CODES, LowerFailure, LowerResult, command_of
from .sanitize import sanitize_text

HOOK_NAMES: Final = frozenset(
    {
        "pre-enqueue",
        "pre-transition",
        "pre-launch",
        "post-link",
        "post-status",
        "post-start-failed",
        "post-pending",
        "post-attention",
    }
)
JOB_EXITS: Final = frozenset({14, 15, 16, 17, 18, 130, 143})
# Exit 12 codes of ticketctl that Apply outcomes decides.
APPLY_OUTCOME_CODES: Final = frozenset({"partial", "outcome_unknown"})
# Exit 12 codes of ticketctl that retrying cannot fix (Events: permanent).
PERMANENT_CODES: Final = frozenset({"rejected", "lookup_incomplete"})
# Exit 12 codes that are permanent for every tool (a refusal to resolve, not a transient failure).
PERMANENT_ANY_TOOL: Final = frozenset({"repo_unresolved"})
MAX_CANDIDATES: Final = 64
_ERROR_ENTRY_ITEMS: Final = 8
_CANDIDATE_LIMIT: Final = 256


class Subject(enum.Enum):
    """What a lower exit 10 is about."""

    NAMED = "named"  # the ticket, claim of a named key or work item the user named
    STORED_AGENT = "stored_agent"  # an agent id ticket-work stored
    STORED_JOB = "stored_job"  # a job id ticket-work stored
    OTHER = "other"


@dataclass(frozen=True)
class CallContext:
    """What the caller knows that the lower result does not say."""

    subject: Subject = Subject.OTHER
    # The call resolved a typed key at ``start`` (Lookup): ticketctl ``ambiguous_site`` (exit 21)
    # is ``ambiguous_key``.
    typed_key: bool = False


@dataclass(frozen=True)
class Attention:
    reason: str
    detail: str | None = None


@dataclass(frozen=True)
class LowerOutcome:
    """ticket-work's result for one lower call.

    ``kind``: ``success``, ``not_found``, ``hook_vetoed``, ``lower_failed``, ``needs_human``,
    ``refused``, ``ambiguous_key``, ``nothing_to_start``, ``internal``, ``job_outcome``.
    ``exit_code`` is ticket-work's exit (a ``job_outcome`` keeps the lower code, which the Job
    command table maps). ``retry``: ``none``, ``transient``, ``permanent``, ``held``,
    ``per_outcome`` (Apply outcomes, Events) or ``per_table`` (Job command). ``error`` is the
    error envelope body for the error exits, else ``None``.
    """

    kind: str
    exit_code: int
    retry: str
    attention: Attention | None = None
    error: Mapping[str, Any] | None = None
    reason: str | None = None  # a nothing_to_start reason, for exit 22
    lower_error: Mapping[str, Any] | None = None  # a job_outcome keeps the lower error object

    @property
    def ok(self) -> bool:
        return self.kind == "success"

    @property
    def transient(self) -> bool:
        return self.retry == "transient"

    def envelope(self) -> dict[str, Any]:
        """The error envelope (``schemas/cli/error.json``); only for an error exit."""
        if self.error is None:
            raise ValueError(f"{self.kind} is not an error exit")
        return {"error": dict(self.error)}


def _body(
    fail: LowerFailure,
    *,
    code: str,
    message: str,
    reason: str | None,
    details: Mapping[str, Any] | None = None,
    hook: str | None = None,
    hook_stderr: str | None = None,
) -> dict[str, Any]:
    merged: dict[str, Any] = dict(fail.details)
    merged.update(details or {})
    return {
        "code": code,
        "message": message,
        "reason": reason,
        "details": merged,
        "tool": fail.tool,
        "lower_code": fail.lower_code,
        "lower_error": fail.lower_error,
        "hook": hook,
        "hook_stderr": hook_stderr,
        "decision_ids": [],
    }


def _error(
    kind: str,
    exit_code: int,
    retry: str,
    fail: LowerFailure,
    *,
    code: str,
    message: str,
    reason: str | None = None,
    attention: Attention | None = None,
    **extra: Any,
) -> LowerOutcome:
    return LowerOutcome(
        kind=kind,
        exit_code=exit_code,
        retry=retry,
        attention=attention,
        error=_body(fail, code=code, message=message, reason=reason, **extra),
    )


def _lower_error_value(fail: LowerFailure, key: str) -> Any:
    return (fail.lower_error or {}).get(key)


def _candidates(fail: LowerFailure) -> list[str]:
    """``details.candidates`` of the lower error: plain strings only, bounded, sanitized."""
    details = _lower_error_value(fail, "details")
    raw = details.get("candidates") if isinstance(details, dict) else None  # pyright: ignore[reportUnknownMemberType]
    if not isinstance(raw, list):
        return []
    items: list[Any] = raw  # pyright: ignore[reportUnknownVariableType]
    return [
        sanitize_text(item, limit=_CANDIDATE_LIMIT)
        for item in items[:MAX_CANDIDATES]
        if isinstance(item, str)
    ]


def _error_entries(result: LowerResult) -> list[Any]:
    """The ``errors`` list of a normal ticket-queue object, bounded and sanitized.

    A string is kept sanitized; a dict is summarized to its string-valued entries; the rest is
    dropped.
    """
    data = result.data
    raw = data.get("errors") if isinstance(data, dict) else None  # pyright: ignore[reportUnknownMemberType]
    if not isinstance(raw, list):
        return []
    out: list[Any] = []
    for item in raw[:MAX_CANDIDATES]:  # pyright: ignore[reportUnknownVariableType]
        if isinstance(item, str):
            out.append(sanitize_text(item, limit=_CANDIDATE_LIMIT))
        elif isinstance(item, dict):
            entry: dict[str, str] = {}
            for key, value in list(item.items())[:_ERROR_ENTRY_ITEMS]:  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
                if isinstance(key, str) and isinstance(value, str):
                    entry[sanitize_text(key, limit=64)] = sanitize_text(
                        value, limit=_CANDIDATE_LIMIT
                    )
            if entry:
                out.append(entry)
    return out


def _has_errors_list(result: LowerResult) -> bool:
    data = result.data
    raw = data.get("errors") if isinstance(data, dict) else None  # pyright: ignore[reportUnknownMemberType]
    return isinstance(raw, list) and len(raw) > 0  # pyright: ignore[reportUnknownArgumentType]


def _exit_12(result: LowerResult, fail: LowerFailure) -> LowerOutcome:
    lower = fail.lower_code
    if result.tool == "ticket-queue" and fail.lower_error is None and _has_errors_list(result):
        # Only ``refresh`` prints a normal object (no error key) with a non-empty ``errors``
        # list on exit 12: that is partial_results with details.errors. Any other ticket-queue
        # exit 12 without an error object (including ``validate``, which has ok/checks[], and a
        # ``refresh`` board that ended truncated/disabled with an empty errors list) falls
        # through to lower_failed.
        # todo(#41): live-verify validate/refresh partial_results shapes
        return _error(
            "lower_failed",
            12,
            "transient",
            fail,
            code="partial_results",
            message=f"{result.tool} reported partial results",
            reason=fail.reason,
            details={"errors": _error_entries(result)},
        )
    if result.tool == "ticketctl" and lower in APPLY_OUTCOME_CODES:
        retry = "per_outcome"
    elif fail.code in PERMANENT_ANY_TOOL or (
        result.tool == "ticketctl" and lower in PERMANENT_CODES
    ):
        retry = "permanent"
    else:
        retry = "transient"
    return _error(
        "lower_failed",
        12,
        retry,
        fail,
        code=fail.code,
        message=f"{result.tool} failed (exit 12)",
        reason=fail.reason,
    )


def _exit_10(result: LowerResult, fail: LowerFailure, ctx: CallContext) -> LowerOutcome:
    if ctx.subject is Subject.NAMED:
        return _error(
            "not_found",
            10,
            "none",
            fail,
            code="not_found",
            message=f"{result.tool} found nothing for the named subject",
            reason=fail.reason,
        )
    attention: Attention | None = None
    if ctx.subject is Subject.STORED_AGENT:
        # The Job step 3 split on details.status (tearing_down -> job_failed, exit 20 not_active)
        # is the caller's (``job.JobCommand._find_agent``); map_lower returns the table row.
        attention = Attention("agent_missing")
    elif ctx.subject is Subject.STORED_JOB:
        attention = Attention("job_failed", "job_missing")
    return _error(
        "lower_failed",
        12,
        "none",
        fail,
        code="lower_failed",
        message=f"{result.tool} did not find what ticket-work stored (exit 10)",
        reason=fail.reason,
        attention=attention,
    )


def _exit_21(result: LowerResult, fail: LowerFailure, ctx: CallContext) -> LowerOutcome:
    if ctx.typed_key and result.tool == "ticketctl" and fail.lower_code == "ambiguous_site":
        return _error(
            "ambiguous_key",
            21,
            "permanent",
            fail,
            code="ambiguous_key",
            message="the key is ambiguous",
            reason=None,
            details={"candidates": _candidates(fail)},
        )
    return _error(
        "lower_failed",
        12,
        "permanent",
        fail,
        code="lower_failed",
        message=f"{result.tool} reported an ambiguity (exit 21)",
        reason=fail.reason,
    )


def _exit_22(result: LowerResult, fail: LowerFailure) -> LowerOutcome:
    if result.tool == "ticket-queue" and command_of(result.tool, result.argv[1:]) == ("next",):
        # ``next`` prints a normal object, so the lower reason is never present: always ``empty``.
        return LowerOutcome("nothing_to_start", 22, "none", reason="empty")
    return _error(
        "lower_failed",
        12,
        "permanent",
        fail,
        code="lower_failed",
        message=f"{result.tool} rejected the input (exit 22)",
        reason=fail.reason,
    )


def _hook_field(fail: LowerFailure, key: str) -> Any:
    """``details.<key>`` of the lower error first (ticketctl), the top level as fallback."""
    details = _lower_error_value(fail, "details")
    if isinstance(details, dict) and key in details:
        return details[key]  # pyright: ignore[reportUnknownVariableType]
    return _lower_error_value(fail, key)


def map_lower(result: LowerResult, ctx: CallContext) -> LowerOutcome:
    """The ticket-work result of a lower call, per the Lower tool exits table."""
    code = result.exit_code
    if code == 0:
        return LowerOutcome("success", 0, "none")
    fail = result.failure()
    if code in JOB_EXITS and result.tool == "agent-spawn":
        return LowerOutcome("job_outcome", code, "per_table", lower_error=fail.lower_error)
    if code == 10:
        return _exit_10(result, fail, ctx)
    if code == 11:
        hook = _hook_field(fail, "hook")
        stderr = _hook_field(fail, "hook_stderr")
        return _error(
            "hook_vetoed",
            11,
            "none",
            fail,
            code="hook_vetoed",
            message=f"a hook of {result.tool} vetoed the action",
            reason=fail.reason,
            details={"lower_error": fail.lower_error},
            hook=hook if isinstance(hook, str) and hook in HOOK_NAMES else None,
            hook_stderr=stderr if isinstance(stderr, str) else None,
        )
    if code == 12:
        return _exit_12(result, fail)
    if code == 13:
        return LowerOutcome("needs_human", 13, "held")
    if code == 20:
        return _error(
            "refused",
            20,
            "per_outcome",
            fail,
            code="refused",
            message=f"{result.tool} refused",
            reason=fail.reason,
            details={"lower_error": fail.lower_error},
        )
    if code == 21:
        return _exit_21(result, fail, ctx)
    if code == 22:
        return _exit_22(result, fail)
    if code == 2:
        return _error(
            "internal",
            1,
            "none",
            fail,
            code="internal",
            message=f"{result.tool} rejected the call as a usage error (a bug of ticket-work)",
            reason=None,
        )
    return _error(
        "lower_failed",
        12,
        "transient",
        fail,
        code="lower_failed",
        message=f"{result.tool} exited {sanitize_text(str(code), limit=16)}",
        reason=fail.reason,
    )


__all__ = [
    "PASS_THROUGH_CODES",
    "Attention",
    "CallContext",
    "LowerOutcome",
    "Subject",
    "map_lower",
]
