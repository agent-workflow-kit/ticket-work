"""Tables of the fake sibling binaries: argv grammar, error code to exit code, shape to exit code.

Everything here is sourced from the sibling's ``docs/interface.md`` (Commands, Global flags, Exit
codes, Output by exit code) at the release pinned in ``tests/sibling_schemas/<tool>/PIN``. The
tables are deliberately small: they cover the commands ticket-work calls, and a combination the
sibling cannot produce is a fake violation (exit 97), not an answer.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Cmd:
    """The argv grammar of one command (flags after the command words)."""

    pos: tuple[int, int] = (0, 0)  # least and most positionals; most -1 is unbounded
    value: frozenset[str] = frozenset()  # flags that take a value
    switch: frozenset[str] = frozenset()  # flags that take none
    write: bool = False  # takes the write-only global flags (``--dry-run``, ``--yes``, ...)
    required: tuple[str, ...] = ()
    one_of: tuple[tuple[str, ...], ...] = ()  # exactly one of each group
    any_of: tuple[tuple[str, ...], ...] = ()  # at least one of each group
    needs: tuple[tuple[str, str], ...] = ()  # (flag, other): the flag needs the other one
    yes_needs: tuple[str, ...] = ()  # ``--yes`` needs these (not checked with ``--dry-run``)
    exclusive: tuple[tuple[str, str], ...] = ()
    pairs_from: int | None = None  # positionals from this index on are ``key=value``
    after_dashes: bool = False  # at least one argument after ``--``
    open_flags: bool = False  # unknown flags pass (documented pass-through flags)
    # (flag, positionals, pairs_from): the form that replaces ``pos`` and ``pairs_from`` when the
    # flag is present
    alt: tuple[str, tuple[int, int], int | None] | None = None


def C(  # noqa: N802  (a constructor shorthand)
    pos: tuple[int, int] = (0, 0), value: str = "", switch: str = "", **kw: Any
) -> Cmd:
    return Cmd(pos=pos, value=frozenset(value.split()), switch=frozenset(switch.split()), **kw)


# Global flags per tool: (value flags, switch flags) for every command, then the same for the
# write commands only. A write-only flag on a read command exits 2.
GLOBALS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "ticketctl": (
        frozenset({"--config", "--site", "--timeout"}),
        frozenset({"--json", "--verbose", "--quiet"}),
    ),
    "ticket-queue": (
        frozenset({"--config", "--site", "--actor", "--decision-id"}),
        frozenset({"--json", "--verbose", "--quiet", "--yes"}),
    ),
    "forgectl": (
        frozenset({"--config", "--timeout"}),
        frozenset({"--json", "--verbose", "--quiet"}),
    ),
    "agent-spawn": (
        frozenset({"--config", "--actor", "--decision-id"}),
        frozenset({"--json", "--verbose", "--quiet", "--yes"}),
    ),
    "jobsctl": (frozenset({"--config"}), frozenset({"--json", "--verbose", "--quiet"})),
    "wtctl": (frozenset({"--config"}), frozenset({"--json", "--verbose", "--quiet"})),
}
WRITE_GLOBALS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "ticketctl": (
        frozenset({"--expect-plan", "--actor", "--decision-id", "--hook"}),
        frozenset({"--dry-run", "--run-hooks", "--yes", "--override-escalation"}),
    ),
    "ticket-queue": (frozenset(), frozenset({"--dry-run"})),
    "forgectl": (
        frozenset({"--actor", "--decision-id"}),
        frozenset({"--yes", "--dry-run", "--override-escalation"}),
    ),
    "agent-spawn": (frozenset(), frozenset({"--dry-run"})),
    "jobsctl": (frozenset({"--actor", "--decision-id"}), frozenset({"--dry-run", "--yes"})),
    "wtctl": (frozenset({"--actor", "--decision-id"}), frozenset({"--dry-run", "--yes"})),
}

_TICKETCTL_YES = ("--expect-plan",)

# agent-spawn, Launch flags (the pass-throughs to claude-session and agent-spawn's own flags) and
# Resume order step 1 (usage checks): resume refuses ``--repo``, the worktree flags and
# ``--ephemeral``, which are therefore not in its list.
_PASS_THROUGH_VALUES = (
    "--kind --mode --skill --plugin-dir --model --timeout --max-turns --permission-profile"
    " --sandbox --setting-sources --env-allow --env-allowlist-only"
)
_PASS_THROUGH_SWITCHES = (
    "--reads-third-party --auto-exit --no-auto-exit --implicit-done --no-implicit-done"
)
_COMMON_VALUES = (
    "--prompt --prompt-file --input-file --placement --term-placement --name --label"
    " --wait-timeout --result-file --hook --cwd"
)
LAUNCH_VALUES = (
    f"{_PASS_THROUGH_VALUES} {_COMMON_VALUES} --repo --worktree --branch --base --ref"
    " --worktree-name"
)
LAUNCH_SWITCHES = (
    f"{_PASS_THROUGH_SWITCHES} --detach --no-bootstrap --copy-env --promote --no-promote"
    " --ephemeral --wait --override-escalation"
)
RESUME_VALUES = f"{_PASS_THROUGH_VALUES} {_COMMON_VALUES} --select --reset"
RESUME_SWITCHES = (
    f"{_PASS_THROUGH_SWITCHES} --fork --allow-tainted --promote --no-promote --wait"
    " --override-escalation"
)
WORKTREE_ONLY_FLAGS = (
    "--branch",
    "--base",
    "--ref",
    "--detach",
    "--worktree-name",
    "--no-bootstrap",
    "--copy-env",
)
MODES = frozenset({"interactive", "headless"})
SANDBOXES = frozenset({"required", "preferred", "off"})
SETTING_SOURCES = frozenset({"user", "project", "local"})
DURATION = re.compile(r"(?=.*[1-9])[0-9]+(\.[0-9]+)?(ms|s|m|h|d)?")
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
RESERVED_LABEL_KEYS = frozenset({"agent", "kind"})
# agent-spawn, Agent statuses (``tests/sibling_schemas/agent-spawn/defs.json``, ``status``): the
# values ``list --status`` accepts
AGENT_STATUSES = frozenset({"launching", "live", "parked", "tearing_down", "torn_down"})


def spawn_problem(command: tuple[str, ...], pairs: list[tuple[str, str | None]]) -> str | None:
    """The value rules of ``agent-spawn launch`` and ``resume`` that the sibling answers with a
    usage error (exit 2): enumerated values, durations, the worktree rules and the exclusive
    flags. ``pairs`` is every flag of the call with its value (``None`` for a switch)."""
    given = {name for name, _ in pairs}
    values: dict[str, list[str]] = {}
    for name, value in pairs:
        if value is not None:
            values.setdefault(name, []).append(value)
    if command == ("list",):
        for value in values.get("--status", []):
            if value not in AGENT_STATUSES:
                return f"--status {value!r} is not an agent status"
        return None
    for value in values.get("--mode", []):
        if value not in MODES:
            return f"--mode {value!r} is not interactive or headless"
    for value in values.get("--sandbox", []):
        if value not in SANDBOXES:
            return f"--sandbox {value!r} is not required, preferred or off"
    for value in values.get("--setting-sources", []):
        if value != "" and not set(value.split(",")) <= SETTING_SOURCES:
            return f"--setting-sources {value!r} is not a comma list of user, project, local"
    for flag in ("--timeout", "--wait-timeout"):
        for value in values.get(flag, []):
            ok = len(value) <= 32 and (
                DURATION.fullmatch(value) is not None or (flag == "--timeout" and value == "none")
            )
            if not ok:
                return f"{flag} {value!r} is not a positive duration"
    for value in values.get("--model", []):
        if value.startswith("-") or not value:
            return "--model must not start with '-'"
    for flag in ("--env-allow", "--env-allowlist-only"):
        for value in values.get(flag, []):
            if ENV_NAME.fullmatch(value) is None and not (
                flag == "--env-allowlist-only" and not value
            ):
                return f"{flag} {value!r} is not a variable name"
    for value in values.get("--label", []):
        key = value.partition("=")[0]
        if "=" not in value or not key or key in RESERVED_LABEL_KEYS:
            return f"--label {value!r} is not key=value with a free key"
    if "--prompt" in given and "--prompt-file" in given:
        return "--prompt with --prompt-file"
    if command == ("launch",):
        mode = (values.get("--worktree") or [None])[-1]
        if mode is not None and mode not in ("new", "none") and not mode.startswith("/"):
            return "--worktree must be new, none or an absolute path"
        if mode == "new" and "--repo" not in given:
            return "--worktree new needs --repo"
        if mode != "new":
            for flag in WORKTREE_ONLY_FLAGS:
                if flag in given:
                    return f"{flag} only goes with --worktree new"
    if command == ("resume",):
        if "--cwd" in given and "--fork" not in given:
            return "--cwd only goes with --fork"
        if any(v.startswith("pre-launch=") for v in values.get("--hook", [])):
            return "--hook pre-launch is refused on a resume"
    return None


GRAMMAR: dict[str, dict[tuple[str, ...], Cmd]] = {
    "ticketctl": {
        ("get",): C((1, 50), "--fields --comments", "--include-adf"),
        ("whoami",): C(switch="--refresh"),
        # ``sites resolve KEY_OR_URL...`` or ``sites resolve --project P`` (ticketctl >= 0.32.0)
        ("sites", "resolve"): C((1, 50), "--project", alt=("--project", (0, 0), None)),
        # ``sprints resolve open|next [--board B] [--project P]``
        ("sprints", "resolve"): C((1, 1), "--board --project"),
        ("transition",): C(
            (1, 1),
            "--to --transition-id --resolution --assign --field --if-status",
            write=True,
            one_of=(("--to", "--transition-id"),),
            yes_needs=_TICKETCTL_YES,
        ),
        ("transitions",): C((1, 1)),
        ("sprint", "add"): C(
            (1, 1), "--sprint --board", write=True, required=("--sprint",), yes_needs=_TICKETCTL_YES
        ),
        ("sprint", "remove"): C((1, 1), "--board", write=True, yes_needs=_TICKETCTL_YES),
        ("update",): C(
            (1, 1),
            "--title --title-file --assign --add-label --remove-label --set",
            write=True,
            any_of=(
                ("--title", "--title-file", "--assign", "--add-label", "--remove-label", "--set"),
            ),
            yes_needs=_TICKETCTL_YES,
        ),
        ("comment",): C(
            (1, 1),
            "--body --body-file --format --dedupe-key",
            write=True,
            one_of=(("--body", "--body-file"),),
            yes_needs=("--expect-plan", "--dedupe-key"),
        ),
    },
    "ticket-queue": {
        ("next",): C(
            value="--board --holder --ttl --label --query --query-file",
            switch="--claim --refresh --default-query",
            write=True,
            needs=(
                ("--holder", "--claim"),
                ("--ttl", "--claim"),
                ("--label", "--claim"),
                ("--dry-run", "--claim"),
            ),
            exclusive=(("--query", "--query-file"), ("--query", "--default-query")),
        ),
        ("claim",): C((1, 1), "--holder --ttl --label", "--renew", write=True),
        ("claims",): C(value="--holder --label --board"),
        ("release",): C((1, 1), "--holder", "--failed --force", write=True),
        ("validate",): C(switch="--probe"),
    },
    "forgectl": {
        ("prs",): C(
            value=(
                "--repo --host --author --review-requested-from --state --updated-since --limit"
                " --query"
            ),
            switch="--draft --no-draft --default-query",
            any_of=(("--repo", "--author", "--review-requested-from", "--query"),),
            exclusive=(
                ("--repo", "--host"),
                ("--draft", "--no-draft"),
                ("--query", "--default-query"),
            ),
        ),
        ("show",): C((1, 1)),
        ("whoami",): C(value="--host"),
        ("snapshot",): C((1, 1), switch="--no-bodies"),
    },
    "agent-spawn": {
        ("launch",): C(value=LAUNCH_VALUES, switch=LAUNCH_SWITCHES, write=True),
        # ``resume (<agent_id> | --select k=v...)``: exactly one of the two forms
        ("resume",): C(
            (1, 1),
            RESUME_VALUES,
            RESUME_SWITCHES,
            write=True,
            alt=("--select", (0, 0), None),
        ),
        ("wait",): C((1, 1), "--timeout --result-file"),
        ("list",): C(
            value="--label --status --session-state --kind --repo --mode --forked-from --since",
            switch="--needs-attention --no-liveness",
        ),
        ("show",): C((1, 1), switch="--no-liveness"),
        # ``label add --session <csession_id> key=value...`` (self-labeling) takes no agent id;
        # ``label remove`` has no such form.
        ("label", "add"): C(
            (2, -1), "--session", write=True, pairs_from=1, alt=("--session", (1, -1), 0)
        ),
        ("label", "remove"): C((2, -1), write=True, pairs_from=1),
        ("teardown",): C((1, 1), "--merged-head", "--force", write=True),
    },
    "jobsctl": {
        ("add",): C(
            value=(
                "--queue --unique-key --priority --cwd --env --pass-env --label --timeout"
                " --max-retries --kill-grace --wait-timeout"
            ),
            switch="--top --pin --no-start --wait",
            write=True,
            after_dashes=True,
        ),
        # ``show (<id> | --unique-key K)``: exactly one of the two.
        ("show",): C(
            (1, 1), "--attempt --unique-key", "--no-output", alt=("--unique-key", (0, 0), None)
        ),
        ("cancel",): C((0, 1), "--wait-timeout", "--force --all", write=True, open_flags=True),
        # jobsctl docs/interface.md, ``retry``: ``retry <id> [--top] [--attempt N] [--timeout D]
        # [--max-retries N] [--kill-grace D]``
        ("retry",): C(
            (1, 1),
            value="--attempt --timeout --max-retries --kill-grace",
            switch="--top",
            write=True,
        ),
        ("resolve",): C((0, 1), write=True, open_flags=True),
        ("capacity",): C(value="--queue"),
    },
    "wtctl": {
        ("locate",): C((1, 1)),
        ("show",): C((1, 1)),
    },
}

# the pinned grammar of agent-spawn (tests/sibling_schemas/agent-spawn/defs.json, ``label``)
LABEL_PAIR = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}=[A-Za-z0-9._:/#@+=,-]{0,256}")
# The error code of a usage failure (exit 2) in each tool's envelope.
USAGE_CODE = {
    "ticketctl": "usage",
    "ticket-queue": "invalid_argument",
    "forgectl": "usage",
    "agent-spawn": "usage",
    "jobsctl": "usage",
    "wtctl": "usage",
}

# --- error code -> the exit codes it can have ---------------------------------------------------

_TICKETCTL_12 = (
    "auth_required bad_credentials forbidden rejected unavailable timeout outcome_unknown"
    " rate_limited provider_changed partial lookup_incomplete"
)
_TICKETCTL_20 = (
    "stale_ticket precondition_failed no_such_transition sprint_closed already_exists declined"
    " read_only not_ticketctl_comment restricted_comment human_comment"
)


def _codes(spec: dict[int, str]) -> dict[str, frozenset[int]]:
    table: dict[str, set[int]] = {}
    for exit_code, codes in spec.items():
        for code in codes.split():
            table.setdefault(code, set()).add(exit_code)
    return {code: frozenset(exits) for code, exits in table.items()}


ERROR_EXITS: dict[str, dict[str, frozenset[int]]] = {
    # ticketctl, Exit codes.
    "ticketctl": _codes(
        {
            1: "internal",
            2: "usage invalid_config",
            10: "not_found",
            11: "vetoed",
            12: _TICKETCTL_12,
            13: "confirmation_required escalated",
            20: _TICKETCTL_20,
            21: (
                "ambiguous_site ambiguous_field ambiguous_transition ambiguous_board"
                " ambiguous_sprint"
            ),
            22: "invalid_request",
        }
    ),
    # ticket-queue, Exit codes (a partial refresh prints its normal object, not an envelope).
    "ticket-queue": _codes(
        {
            1: "internal",
            2: "invalid_argument",
            10: "not_found",
            12: (
                "partial_results lower_failed rerank_failed unavailable tui_missing tool_missing"
                " tool_too_old schema_newer not_implemented"
            ),
            20: "refused",
            21: "ambiguous_key",
        }
    ),
    # forgectl, Exit codes (partial_results of prs, poll and whoami is a normal object with
    # errors; see SHAPE_EXITS).
    "forgectl": _codes(
        {
            1: "internal",
            2: "usage config_invalid invalid_pr body_too_large method_required",
            10: "not_found",
            11: "vetoed",
            12: (
                "auth_required permission_denied rate_limited upstream_error network_error"
                " tool_missing host_rejected outcome_unknown outcome_partial merge_unverified"
                " invalid_position quick_action_ran approved_stale_head wrong_host_response"
                " audit_unavailable audit_failed unsupported_host_version"
            ),
            13: "confirmation_required escalated",
            20: "refused",
        }
    ),
    # agent-spawn, Exit codes and Error envelope (130 and 143: launch_failed, cause interrupted).
    "agent-spawn": _codes(
        {
            1: "internal",
            2: "usage config_invalid",
            10: "not_found",
            11: "vetoed",
            12: (
                "tool_missing handoff_failed no_window no_run worktree_gone partial failed"
                " schema_newer launch_failed"
            ),
            13: "escalated confirmation_required",
            20: "refused",
            21: "ambiguous",
            130: "launch_failed",
            143: "launch_failed",
        }
    ),
    # jobsctl, Exit codes.
    "jobsctl": _codes(
        {
            1: "busy internal",
            2: "usage config_invalid tui_missing",
            10: "not_found unknown_queue",
            11: "vetoed",
            12: "cancel_pending version_skew",
            13: "needs_human",
            20: "refused",
            21: "ambiguous",
            130: "interrupted",
        }
    ),
    # wtctl, Exit codes (exit 1 holds internal, partial and io_error).
    "wtctl": _codes(
        {
            1: "internal partial io_error",
            2: "usage config_invalid",
            10: "not_found",
            11: "vetoed",
            12: (
                "git_too_old remote_mismatch clone_failed auth_required fetch_failed ref_not_found"
                " create_failed unsafe_repo_config bootstrap_failed extract_invalid busy"
            ),
            13: "confirmation_required escalated",
            20: "refused",
            21: "ambiguous",
        }
    ),
}
# Exits whose error envelope must carry a non-null ``reason``.
REASON_REQUIRED_EXITS: dict[str, frozenset[int]] = {
    "ticketctl": frozenset({2, 20, 22}),
    "ticket-queue": frozenset({20}),
    "forgectl": frozenset({20}),
    "agent-spawn": frozenset({20}),
    "jobsctl": frozenset({20}),
    "wtctl": frozenset({20}),
}
# Error codes that are never an envelope: the normal object is printed (forgectl, Output by exit
# code: exit 12 from prs, poll and whoami).
NEVER_ENVELOPE: dict[str, frozenset[str]] = {"forgectl": frozenset({"partial_results"})}

# --- success shape -> the exit code it goes with ------------------------------------------------

# agent-spawn, Outcome table: the exit code of each run outcome (a timed out wait is 22).
OUTCOME_EXIT = {
    "done": 0,
    "vetoed": 11,
    "not-started": 12,
    "blocked": 13,
    "needs-input": 13,
    "escalated": 13,
    "exited-unreported": 14,
    "killed": 15,
    "timeout": 16,
    "lost": 17,
    "failed": 18,
}


def shape_exits(tool: str, stem: str, payload: Any) -> frozenset[int] | None:
    """The exit codes a printed object of schema ``stem`` can have, or ``None`` when any."""
    if not isinstance(payload, dict):
        return None
    data: dict[str, Any] = payload  # pyright: ignore[reportUnknownVariableType]
    if tool == "ticket-queue" and stem == "next":
        # ticket-queue, Exit codes: 22 prints ``{"empty": true, ...}``, every other exit 0.
        return frozenset({22 if data.get("empty") is True else 0})
    if tool == "ticket-queue" and stem == "validate":
        # ticket-queue, Exit codes: 12 (partial_results, normal output) when a check fails.
        return frozenset({0 if data.get("ok") is True else 12})
    if tool == "forgectl" and stem in ("prs", "whoami"):
        # forgectl, prs: exit 12 (partial_results) exactly when a host failed (``errors``).
        return frozenset({12 if data.get("errors") else 0})
    if tool == "agent-spawn" and stem in ("launch", "resume", "wait"):
        if data.get("timed_out") is True:
            return frozenset({22})
        outcome = data.get("outcome")
        return frozenset({OUTCOME_EXIT[outcome]}) if outcome in OUTCOME_EXIT else None
    if "would_refuse" in data and stem.endswith("dry-run"):
        # agent-spawn and forgectl: every dry run exits 20 exactly when ``would_refuse`` is set.
        return frozenset({20 if data["would_refuse"] else 0})
    return frozenset({0})
