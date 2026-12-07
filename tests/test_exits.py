"""The lower-exit mapping table (docs/interface.md, Lower tool exits)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests.helpers import validate_against
from ticket_work.exits import Attention, CallContext, LowerOutcome, Subject, map_lower
from ticket_work.gateway import LowerResult


def result(
    code: int,
    error: Any = None,
    *,
    tool: str = "ticketctl",
    args: tuple[str, ...] = ("get", "K-1"),
    stderr: str = "",
    data: Any = None,
) -> LowerResult:
    if error is not None:
        data = {"error": error}
    return LowerResult(
        argv=("/bin/" + tool, *args),
        exit_code=code,
        stdout=json.dumps(data) if data is not None else "",
        stderr=stderr,
        tool=tool,
        data=data,
    )


OTHER = CallContext(Subject.OTHER)


def checked(out: LowerOutcome) -> LowerOutcome:
    """Every error outcome has a schema-valid envelope that survives JSON."""
    if out.error is not None:
        env = out.envelope()
        validate_against("cli/error.json", json.loads(json.dumps(env)))
    return out


def test_exit_0_is_success() -> None:
    out = checked(map_lower(result(0, data={"status": "unchanged"}), OTHER))
    assert (out.kind, out.exit_code, out.retry, out.ok, out.error) == (
        "success",
        0,
        "none",
        True,
        None,
    )


def test_exit_10_named_subject_is_not_found() -> None:
    out = checked(map_lower(result(10, {"code": "not_found"}), CallContext(Subject.NAMED)))
    assert (out.exit_code, out.error["code"], out.retry) == (10, "not_found", "none")  # type: ignore[index]
    assert out.attention is None


def test_exit_10_other_is_lower_failed() -> None:
    out = checked(map_lower(result(10, {"code": "not_found"}), OTHER))
    assert (out.exit_code, out.error["code"], out.retry, out.attention) == (  # type: ignore[index]
        12,
        "lower_failed",
        "none",
        None,
    )


def test_exit_10_stored_agent_sets_agent_missing() -> None:
    ctx = CallContext(Subject.STORED_AGENT)
    out = checked(map_lower(result(10, {"code": "not_found"}, tool="agent-spawn"), ctx))
    assert out.exit_code == 12
    assert out.attention == Attention("agent_missing")


def test_exit_10_stored_job_sets_job_failed_job_missing() -> None:
    ctx = CallContext(Subject.STORED_JOB)
    out = checked(map_lower(result(10, tool="jobsctl"), ctx))
    assert out.exit_code == 12
    assert out.attention == Attention("job_failed", "job_missing")


def test_exit_11_is_hook_vetoed_with_hook() -> None:
    err = {
        "code": "hook_vetoed",
        "details": {"hook": "pre-transition", "hook_stderr": "no\x1b[2J"},
    }
    out = checked(map_lower(result(11, err), OTHER))
    body = out.error
    assert body is not None
    assert (out.exit_code, body["code"], out.retry) == (11, "hook_vetoed", "none")
    assert body["tool"] == "ticketctl"
    assert body["hook"] == "pre-transition"
    assert body["hook_stderr"] == "no<U+001B>[2J"
    assert body["details"]["lower_error"] == body["lower_error"]
    assert body["lower_error"]["details"]["hook"] == "pre-transition"


@pytest.mark.parametrize("tool", ["wtctl", "forgectl", "agent-spawn"])
def test_exit_11_top_level_hook_is_the_fallback(tool: str) -> None:
    err = {"code": "hook_vetoed", "hook": "pre-launch", "hook_stderr": "no"}
    body = checked(map_lower(result(11, err, tool=tool), OTHER)).error
    assert body is not None
    assert (body["hook"], body["hook_stderr"]) == ("pre-launch", "no")


def test_exit_11_nested_hook_wins_over_top_level() -> None:
    err = {"hook": "pre-enqueue", "details": {"hook": "pre-launch"}}
    body = checked(map_lower(result(11, err), OTHER)).error
    assert body is not None
    assert body["hook"] == "pre-launch"


@pytest.mark.parametrize("hook", ["rm -rf", "", 7, None, ["pre-enqueue"], "PRE-ENQUEUE"])
def test_exit_11_unknown_hook_is_null(hook: Any) -> None:
    for err in ({"hook": hook}, {"details": {"hook": hook}}):
        out = checked(map_lower(result(11, err), OTHER))
        assert out.error["hook"] is None  # type: ignore[index]
        assert out.error["details"]["lower_error"] == out.error["lower_error"]  # type: ignore[index]


def test_exit_11_without_envelope() -> None:
    out = checked(map_lower(result(11, stderr="vetoed\x1b[31m"), OTHER))
    assert out.exit_code == 11
    assert out.error["hook"] is None  # type: ignore[index]


def test_exit_12_partial_results_is_transient() -> None:
    out = checked(map_lower(result(12, {"code": "partial_results"}, tool="forgectl"), OTHER))
    assert (out.exit_code, out.error["code"], out.retry) == (12, "partial_results", "transient")  # type: ignore[index]


@pytest.mark.parametrize("tool", ["forgectl", "wtctl", "ticketctl"])
def test_exit_12_repo_unresolved_is_permanent(tool: str) -> None:
    out = checked(map_lower(result(12, {"code": "repo_unresolved"}, tool=tool), OTHER))
    assert (out.exit_code, out.error["code"], out.retry) == (12, "repo_unresolved", "permanent")  # type: ignore[index]


@pytest.mark.parametrize("code", ["tool_missing", "tool_too_old", "schema_newer"])
def test_exit_12_missing_old_newer_are_transient(code: str) -> None:
    out = checked(map_lower(result(12, {"code": code}), OTHER))
    assert (out.error["code"], out.retry) == (code, "transient")  # type: ignore[index]


@pytest.mark.parametrize("code", ["rejected", "lookup_incomplete"])
def test_exit_12_ticketctl_permanent_codes(code: str) -> None:
    out = checked(map_lower(result(12, {"code": code}), OTHER))
    assert (out.error["code"], out.error["lower_code"], out.retry) == (  # type: ignore[index]
        "lower_failed",
        code,
        "permanent",
    )


def test_exit_12_permanent_codes_of_another_tool_stay_transient() -> None:
    out = checked(map_lower(result(12, {"code": "rejected"}, tool="forgectl"), OTHER))
    assert out.retry == "transient"


@pytest.mark.parametrize("code", ["partial", "outcome_unknown"])
def test_exit_12_apply_outcome_codes(code: str) -> None:
    out = checked(map_lower(result(12, {"code": code}), OTHER))
    assert (out.exit_code, out.error["code"], out.retry) == (12, "lower_failed", "per_outcome")  # type: ignore[index]
    assert out.error["lower_code"] == code  # type: ignore[index]


def test_exit_12_apply_outcome_codes_of_another_tool_are_transient() -> None:
    assert map_lower(result(12, {"code": "partial"}, tool="wtctl"), OTHER).retry == "transient"


@pytest.mark.parametrize("code", ["auth_required", "rate_limited", "whatever"])
def test_exit_12_the_rest_is_transient(code: str) -> None:
    out = checked(map_lower(result(12, {"code": code, "reason": "slow_down"}), OTHER))
    assert (out.error["code"], out.retry, out.error["reason"]) == (  # type: ignore[index]
        "lower_failed",
        "transient",
        "slow_down",
    )


def test_exit_13_needs_a_human_and_is_held() -> None:
    out = checked(map_lower(result(13, {"code": "escalated"}), OTHER))
    assert (out.kind, out.exit_code, out.retry, out.error) == ("needs_human", 13, "held", None)


def test_exit_20_keeps_the_lower_reason_and_error() -> None:
    err = {"code": "refused", "reason": "stale_ticket", "details": {"x": 1}}
    out = checked(map_lower(result(20, err), OTHER))
    body = out.error
    assert body is not None
    assert (out.exit_code, body["code"], body["reason"], out.retry) == (
        20,
        "refused",
        "stale_ticket",
        "per_outcome",
    )
    assert body["details"]["lower_error"] == body["lower_error"] == err


@pytest.mark.parametrize("reason", ["Bad Reason", "x" * 65, 5, "", "a-b", None])
def test_exit_20_invalid_reason_becomes_null(reason: Any) -> None:
    out = checked(map_lower(result(20, {"reason": reason}), OTHER))
    assert out.error["reason"] is None  # type: ignore[index]


def test_exit_21_ticketctl_typed_key_is_ambiguous_key() -> None:
    err = {
        "code": "ambiguous_site",
        "details": {"candidates": ["a:K-1", "b:K-1", 7, "c\x1b]0;x\x07"]},
    }
    out = checked(
        map_lower(result(21, err, args=("sites", "resolve", "K-1")), CallContext(typed_key=True))
    )
    body = out.error
    assert body is not None
    assert (out.exit_code, body["code"], out.retry) == (21, "ambiguous_key", "permanent")
    assert body["details"]["candidates"] == ["a:K-1", "b:K-1", "c<U+001B>]0;x<U+0007>"]


@pytest.mark.parametrize("cands", ["a:K-1", {"a": 1}, None, [[1]], list(range(5))])
def test_exit_21_odd_candidates_give_an_empty_list(cands: Any) -> None:
    err = {"code": "ambiguous_site", "details": {"candidates": cands}}
    out = checked(map_lower(result(21, err), CallContext(typed_key=True)))
    assert out.error["details"]["candidates"] == []  # type: ignore[index]


def test_exit_21_candidates_are_bounded() -> None:
    err = {"code": "ambiguous_site", "details": {"candidates": [f"s:K-{i}" for i in range(500)]}}
    out = checked(map_lower(result(21, err), CallContext(typed_key=True)))
    assert len(out.error["details"]["candidates"]) == 64  # type: ignore[index]


@pytest.mark.parametrize("code", ["ambiguous_transition", "ambiguous_sprint", "ambiguous_board"])
def test_exit_21_ticketctl_other_codes_stay_lower_failed_with_typed_key(code: str) -> None:
    ctx = CallContext(typed_key=True)
    out = checked(map_lower(result(21, {"code": code, "details": {"candidates": ["a"]}}), ctx))
    assert (out.exit_code, out.error["code"], out.retry) == (12, "lower_failed", "permanent")  # type: ignore[index]


@pytest.mark.parametrize(
    ("tool", "ctx"),
    [
        ("ticketctl", CallContext()),
        ("wtctl", CallContext(typed_key=True)),
        ("agent-spawn", CallContext(typed_key=True)),
        ("ticket-queue", CallContext(typed_key=True)),
    ],
)
def test_exit_21_everywhere_else_is_lower_failed_never_21(tool: str, ctx: CallContext) -> None:
    out = checked(map_lower(result(21, {"code": "ambiguous_site"}, tool=tool), ctx))
    assert (out.exit_code, out.error["code"], out.retry) == (12, "lower_failed", "permanent")  # type: ignore[index]


def test_exit_22_from_ticket_queue_next_is_nothing_to_start_empty() -> None:
    normal = {"candidate": None, "warnings": [], "complete": True}
    r = result(22, tool="ticket-queue", args=("next", "--json"), data=normal)
    out = checked(map_lower(r, OTHER))
    assert (out.kind, out.exit_code, out.reason, out.error) == (
        "nothing_to_start",
        22,
        "empty",
        None,
    )


@pytest.mark.parametrize("reason", ["mystery", "no_capacity", None])
def test_exit_22_nothing_to_start_reason_is_always_empty(reason: Any) -> None:
    out = checked(
        map_lower(result(22, {"reason": reason}, tool="ticket-queue", args=("next",)), OTHER)
    )
    assert (out.kind, out.reason) == ("nothing_to_start", "empty")


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("ticketctl", ("next",)),
        ("ticketctl", ("update", "K-1")),
        ("ticket-queue", ("claims",)),
        ("agent-spawn", ("wait",)),
        ("jobsctl", ("show", "jb-1")),
        ("wtctl", ("show",)),
    ],
)
def test_exit_22_everywhere_else_is_lower_failed(tool: str, args: tuple[str, ...]) -> None:
    out = checked(
        map_lower(result(22, {"code": "missing_required_fields"}, tool=tool, args=args), OTHER)
    )
    assert (out.exit_code, out.error["code"], out.retry) == (12, "lower_failed", "permanent")  # type: ignore[index]


def test_exit_2_is_internal() -> None:
    out = checked(map_lower(result(2, {"code": "invalid_argument", "message": "bad"}), OTHER))
    assert (out.kind, out.exit_code, out.error["code"], out.retry) == (  # type: ignore[index]
        "internal",
        1,
        "internal",
        "none",
    )
    assert out.error["lower_error"]["code"] == "invalid_argument"  # type: ignore[index]


@pytest.mark.parametrize("code", [14, 15, 16, 17, 18, 130, 143])
def test_job_exits_of_agent_spawn_are_left_to_the_job_command(code: int) -> None:
    out = checked(map_lower(result(code, tool="agent-spawn", args=("wait", "ag-1")), OTHER))
    assert (out.kind, out.exit_code, out.retry, out.error) == (
        "job_outcome",
        code,
        "per_table",
        None,
    )


@pytest.mark.parametrize("tool", ["ticketctl", "ticket-queue", "forgectl", "jobsctl", "wtctl"])
def test_job_exits_of_other_tools_are_unknown_codes(tool: str) -> None:
    out = checked(map_lower(result(14, tool=tool), OTHER))
    assert (out.exit_code, out.retry) == (12, "transient")


@pytest.mark.parametrize("code", [1, 3, 9, 19, 23, 99, 127, 137, 255, 256, -9, 10**9])
def test_any_other_code_is_transient_lower_failed(code: int) -> None:
    out = checked(map_lower(result(code, {"code": "weird"}, stderr="boom"), OTHER))
    assert (out.kind, out.exit_code, out.error["code"], out.retry) == (  # type: ignore[index]
        "lower_failed",
        12,
        "lower_failed",
        "transient",
    )


def test_every_exit_code_yields_a_valid_envelope_or_no_error() -> None:
    for tool in ("ticketctl", "ticket-queue", "forgectl", "agent-spawn", "jobsctl", "wtctl"):
        for code in range(-1, 260):
            for ctx in (
                CallContext(),
                CallContext(Subject.NAMED, True),
                CallContext(Subject.STORED_JOB),
            ):
                checked(map_lower(result(code, {"code": "x", "reason": "y"}, tool=tool), ctx))


HOSTILE: list[Any] = [
    {"code": "\x1b[2Jevil", "reason": "BAD\n", "message": "\x07" * 5000},
    {
        "code": "A" * 10_000,
        "reason": "r" * 10_000,
        "details": {"a": {"b": {"c": {"d": {"e": {"f": {"g": 1}}}}}}},
    },
    {"code": ["x"], "reason": {"a": 1}, "hook": {"x": 1}, "hook_stderr": 5},
    {"code": None, "reason": None, "details": None, "candidates": None},
    {"code": "ok", "extra": "x" * 100_000},
    {"code": "ok", "big": [{"k": "v" * 900}] * 64},
    {"code": float("nan")},
    {"hook": "pre-enqueue", "hook_stderr": "‮" + "z" * 100_000},
    {"decision_ids": ["x"] * 100, "lower_code": "x", "tool": "rm"},
    {"details": {"candidates": ["‮" * 10_000] * 100}},
    {"\x1b[31m": "key"},
    {"code": "tool_missing\n"},
]


@pytest.mark.parametrize("code", [0, 2, 10, 11, 12, 13, 14, 20, 21, 22, 99])
@pytest.mark.parametrize("error", range(len(HOSTILE)))
def test_hostile_lower_envelopes_never_break_ours(code: int, error: int) -> None:
    for tool, args in (
        ("ticketctl", ("get",)),
        ("ticket-queue", ("next",)),
        ("agent-spawn", ("wait",)),
    ):
        for ctx in (CallContext(), CallContext(Subject.NAMED, True)):
            out = checked(map_lower(result(code, HOSTILE[error], tool=tool, args=args), ctx))
            if out.error is not None:
                assert out.error["code"] in {
                    "internal",
                    "not_found",
                    "hook_vetoed",
                    "lower_failed",
                    "refused",
                    "ambiguous_key",
                    "tool_missing",
                    "tool_too_old",
                    "partial_results",
                    "repo_unresolved",
                    "schema_newer",
                }
                assert out.error["tool"] == tool
                assert out.error["decision_ids"] == []


@pytest.mark.parametrize(
    "data", [None, [], "text", 5, [{"error": {}}], {"error": "str"}, {"error": []}]
)
def test_non_object_lower_output(data: Any) -> None:
    for code in (10, 11, 12, 20, 21, 22, 2, 99):
        r = LowerResult(("/bin/ticketctl",), code, "", "", "ticketctl", data)
        checked(map_lower(r, CallContext(Subject.NAMED, True)))


def test_stderr_is_sanitized_and_bounded_in_details() -> None:
    out = checked(map_lower(result(99, stderr="\x1b[2J" + "x" * 100_000), OTHER))
    stderr = out.error["details"]["stderr"]  # type: ignore[index]
    assert "\x1b" not in stderr and len(stderr) <= 2048


def test_envelope_of_a_non_error_exit_is_a_bug() -> None:
    with pytest.raises(ValueError):
        map_lower(result(0), OTHER).envelope()


def queue_partial(errors: Any) -> LowerResult:
    data = {"ok": False, "errors": errors}
    return result(12, tool="ticket-queue", args=("refresh", "--json"), data=data)


def test_ticket_queue_exit_12_normal_object_is_partial_results() -> None:
    out = checked(
        map_lower(queue_partial(["a\x1b[2J", {"board": "b", "n": 5, "e": "boom"}, 7]), OTHER)
    )
    body = out.error
    assert body is not None
    assert (out.exit_code, body["code"], out.retry) == (12, "partial_results", "transient")
    assert body["details"]["errors"] == ["a<U+001B>[2J", {"board": "b", "e": "boom"}]


def test_ticket_queue_partial_results_errors_are_capped_at_64() -> None:
    out = checked(map_lower(queue_partial([f"e{i}" for i in range(500)]), OTHER))
    assert len(out.error["details"]["errors"]) == 64  # type: ignore[index]


def test_ticket_queue_partial_results_drops_entries_that_reduce_to_empty() -> None:
    out = checked(map_lower(queue_partial([{"details": {"x": 1}}, {"code": "a"}]), OTHER))
    assert out.error["details"]["errors"] == [{"code": "a"}]  # type: ignore[index]


def test_ticket_queue_partial_results_with_every_entry_dropped_keeps_an_empty_list() -> None:
    out = checked(map_lower(queue_partial([7, {"details": {"x": 1}}]), OTHER))
    assert out.error["code"] == "partial_results"  # type: ignore[index]
    assert out.error["details"]["errors"] == []  # type: ignore[index]


@pytest.mark.parametrize("errors", [[], "x", None, {"a": 1}])
def test_ticket_queue_exit_12_without_errors_list_is_lower_failed(errors: Any) -> None:
    out = checked(map_lower(queue_partial(errors), OTHER))
    assert out.error["code"] == "lower_failed"  # type: ignore[index]


def test_other_tool_exit_12_normal_object_is_not_partial_results() -> None:
    r = result(12, tool="forgectl", data={"errors": ["x"]})
    assert checked(map_lower(r, OTHER)).error["code"] == "lower_failed"  # type: ignore[index]


def test_job_outcome_keeps_the_lower_error() -> None:
    err = {"code": "interrupted", "message": "stop\x1b[2J"}
    r = result(130, err, tool="agent-spawn", args=("launch",))
    out = checked(map_lower(r, OTHER))
    assert out.kind == "job_outcome"
    assert out.lower_error == {"code": "interrupted", "message": "stop<U+001B>[2J"}
