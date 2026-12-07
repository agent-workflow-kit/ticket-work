"""Hook execution (docs/interface.md, Hooks; design guide section 8).

``Hooks`` runs the commands configured under ``hooks.<name>`` plus the per-invocation
``--hook NAME=CMD`` ones, in that order, each as ``/bin/sh -c CMD`` in its own process group
(``Gateway.run_hook``). A hook gets exactly one thing about the ticket: the JSON payload on stdin,
validated against ``schemas/hooks/<name>.json`` first (keys, ids, enums and counts, never ticket
text). Its environment is a fixed base plus three names; argv holds only the configured command.

* ``run_pre`` (``pre-enqueue``, ``pre-transition``, ``pre-launch``): exit 0 continues, exit 13
  escalates (the remaining hooks still run), any other non-zero exit, a timeout, output over the
  cap, a signal death or a hook that cannot start vetoes at once and later hooks do not run.
* ``run_post`` (the five ``post-`` hooks): every command runs; the result says whether delivery
  succeeded (the outbox retries, ``outbox.py``). A post hook never raises for its own failure.

What a hook prints is untrusted: stderr is sanitized and cut before it is kept, stdout is read
only for a ``decision_id`` that matches the grammar and for the gate signal (``gate_allows``:
exit 0 and ``{"enforced": true, "decision": "allow"}``). Both are capped by the gateway.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from jsonschema.exceptions import best_match

from . import schemafiles
from .audit import append_log
from .gateway import HOOK_OUTPUT_CAP, Gateway
from .sanitize import sanitize_text

PRE_HOOKS = ("pre-enqueue", "pre-transition", "pre-launch")
POST_HOOKS = ("post-link", "post-status", "post-start-failed", "post-pending", "post-attention")
HOOK_NAMES = (*PRE_HOOKS, *POST_HOOKS)

DEFAULT_TIMEOUT_SECONDS = 30.0
ESCALATE_EXIT = 13
# The payload goes to a child's stdin; the schemas keep it far below this.
MAX_PAYLOAD_BYTES = 64 * 1024
# What is kept of a hook's stderr (it is shown as the veto reason).
STDERR_LIMIT = 4096
MAX_DECISION_IDS = 16
# Docs/interface.md, Hooks: a hook's returned decision_id (no leading ``-``).
DECISION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@/-]{0,127}")
# The fixed base of the hook environment (the Slot contract's base) and the names added to it.
ENV_BASE = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "TERM", "TZ")
SHELL = "/bin/sh"

_TIMEOUT_RE = re.compile(r"([1-9][0-9]*)(ms|s|m)")
_WORK_ID_RE = re.compile(r"[A-Za-z0-9._:-]{1,128}")


class HookError(Exception):
    """A misuse by ticket-work's own code (a bug: exit 1): an unknown hook name, a payload that
    breaks its schema or is too large."""


def log_event_dropped(state_dir: Path | None, hook: str, raw_payload: str, event_id: str) -> None:
    """Log at ``error`` an outbox event that will never be delivered although no hook failed on
    it just now (a row dead at its attempt limit, or pushed out by the pending bound). The record
    is a ``hook`` record with exit 0: the closed log schema has no field for the reason. Nothing
    is logged without a state directory or when the stored payload has no actor to name."""
    if state_dir is None:
        return
    try:
        data: Any = json.loads(raw_payload)
        actor = data["actor"]
        decision_ids = data["decision_ids"]
    except (ValueError, KeyError, TypeError):
        return
    append_log(
        state_dir,
        {
            "event": "hook",
            "level": "error",
            "actor": actor,
            "decision_ids": decision_ids,
            "hook": hook,
            "event_id": event_id,
            "exit": 0,
            "timed_out": False,
        },
    )


@dataclass(frozen=True)
class HookSpec:
    """One configured command: ``timeout`` in seconds; ``async_`` is the config flag."""

    cmd: str
    timeout: float = DEFAULT_TIMEOUT_SECONDS
    async_: bool = False
    source: Literal["config", "flag"] = "config"


def parse_timeout(value: int | str) -> float:
    """Seconds of a hook timeout: an integer, or ``30s``, ``2m``, ``1500ms`` (1 to 600 seconds)."""
    if isinstance(value, bool):
        raise ValueError(f"not a hook timeout: {value!r}")
    if isinstance(value, int):
        seconds = float(value)
    else:
        match = _TIMEOUT_RE.fullmatch(value)
        if match is None:
            raise ValueError(f"not a hook timeout: {value!r}")
        amount = int(match.group(1))
        seconds = {"ms": amount / 1000, "s": float(amount), "m": amount * 60.0}[match.group(2)]
    if not 1 <= seconds <= 600:
        raise ValueError(f"a hook timeout is 1 to 600 seconds: {value!r}")
    return seconds


def specs_for(
    config_data: Mapping[str, Any], name: str, cli_hooks: Sequence[str] = ()
) -> list[HookSpec]:
    """The commands of hook ``name``: the configured list in order, then the ``--hook NAME=CMD``
    flags of this invocation in order (they run in addition)."""
    if name not in HOOK_NAMES:
        raise HookError(f"unknown hook {name!r}")
    found: list[HookSpec] = []
    entries = (config_data.get("hooks") or {}).get(name) or []
    for entry in entries:
        raw_timeout = entry.get("timeout", DEFAULT_TIMEOUT_SECONDS)
        found.append(
            HookSpec(
                cmd=entry["cmd"],
                timeout=parse_timeout(raw_timeout)
                if isinstance(raw_timeout, (int, str))
                else DEFAULT_TIMEOUT_SECONDS,
                async_=bool(entry.get("async", False)),
            )
        )
    for flag in cli_hooks:
        flag_name, sep, command = flag.partition("=")
        if sep and flag_name == name and command:
            found.append(HookSpec(cmd=command, source="flag"))
    return found


def hook_env(
    source: Mapping[str, str], pass_env: Sequence[str], hook: str, work_id: str
) -> dict[str, str]:
    """The environment of a hook: the fixed base (``ENV_BASE`` and ``LC_*``) taken from ``source``
    minus the ``jobs.pass_env`` names, plus ``TICKET_WORK_HOOK``, ``TICKET_WORK_ID`` and
    ``TICKET_WORK_OBJECT_TYPE``. Nothing else is inherited and no ticket text is ever put here."""
    if hook not in HOOK_NAMES or not _WORK_ID_RE.fullmatch(work_id):
        raise HookError("a hook environment needs a hook name and a work id")
    dropped = set(pass_env)
    env = {
        name: value
        for name, value in source.items()
        if (name in ENV_BASE or name.startswith("LC_")) and name not in dropped
    }
    env["TICKET_WORK_HOOK"] = hook
    env["TICKET_WORK_ID"] = work_id
    env["TICKET_WORK_OBJECT_TYPE"] = "work"
    return env


def validate_payload(name: str, payload: Mapping[str, Any]) -> None:
    """Raise ``HookError`` unless ``payload`` is valid against ``schemas/hooks/<name>.json``."""
    if name not in HOOK_NAMES:
        raise HookError(f"unknown hook {name!r}")
    error = best_match(schemafiles.validator(f"hooks/{name}.json").iter_errors(dict(payload)))
    if error is not None:
        where = "/".join(str(p) for p in error.absolute_path) or "(root)"
        raise HookError(f"{name} payload is invalid at {where}: {error.message[:200]}")


def encode_payload(name: str, payload: Mapping[str, Any]) -> str:
    """The validated payload as one line of ASCII JSON, at most ``MAX_PAYLOAD_BYTES``."""
    validate_payload(name, payload)
    text = json.dumps(dict(payload), ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    if len(text) > MAX_PAYLOAD_BYTES:
        raise HookError(f"{name} payload is larger than {MAX_PAYLOAD_BYTES} bytes")
    return text + "\n"


def _reject_constant(name: str) -> Any:
    raise ValueError(name)


def decision_ids_of(stdout: str) -> list[str]:
    """The valid ``decision_id`` values of a hook's stdout: a JSON object with ``decision_id`` as
    a string or a list of strings; anything else yields none. Values that break the grammar are
    dropped."""
    text = stdout.strip()
    if not text.startswith("{"):
        return []
    try:
        data = json.loads(text, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        return []
    if not isinstance(data, dict):
        return []
    raw: Any = data.get("decision_id")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    values: list[Any] = [raw] if isinstance(raw, str) else raw if isinstance(raw, list) else []  # pyright: ignore[reportUnknownVariableType]
    found: list[str] = []
    for value in values[:MAX_DECISION_IDS]:  # pyright: ignore[reportUnknownVariableType]
        if isinstance(value, str) and DECISION_ID_RE.fullmatch(value) and value not in found:
            found.append(value)
    return found


def gate_allows_of(stdout: str) -> bool:
    """Whether a hook's stdout is the gate signal: a JSON object with ``"enforced": true`` and
    ``"decision": "allow"`` (docs/interface.md, Confirmation matrix, row 4); else it is not."""
    text = stdout.strip()
    if not text.startswith("{"):
        return False
    try:
        data = json.loads(text, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        return False
    return (
        isinstance(data, dict)
        and data.get("enforced") is True  # pyright: ignore[reportUnknownMemberType]
        and data.get("decision") == "allow"  # pyright: ignore[reportUnknownMemberType]
    )


@dataclass(frozen=True)
class HookOutcome:
    """One command that ran (or failed to start)."""

    hook: str
    cmd_source: str
    exit_code: int
    timed_out: bool = False
    output_too_large: bool = False
    spawn_error: str | None = None
    stderr: str = ""
    decision_ids: tuple[str, ...] = ()
    async_: bool = False
    # Exit 0 and stdout ``{"enforced": true, "decision": "allow"}``: the gate auto-confirm signal.
    gate_allows: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.failed_to_finish

    @property
    def failed_to_finish(self) -> bool:
        return self.timed_out or self.output_too_large or self.spawn_error is not None

    @property
    def escalated(self) -> bool:
        return self.exit_code == ESCALATE_EXIT and not self.failed_to_finish

    @property
    def log_exit(self) -> int:
        """The exit for ``log.jsonl``: a signal death is 128 plus the signal."""
        return self.exit_code if self.exit_code >= 0 else 128 - self.exit_code


@dataclass(frozen=True)
class PreResult:
    """``verdict``: ``continue`` (every hook exited 0), ``escalate`` (one exited 13, none
    vetoed) or ``veto``. ``decision_ids`` are every valid id the hooks returned, in order."""

    verdict: Literal["continue", "escalate", "veto"]
    outcomes: tuple[HookOutcome, ...] = ()
    decision_ids: tuple[str, ...] = ()
    vetoed_by: HookOutcome | None = None
    escalated_by: HookOutcome | None = None

    @property
    def gate_allows(self) -> bool:
        """At least one hook ran and every hook that ran gave the gate signal (``allow``)."""
        return bool(self.outcomes) and all(o.gate_allows for o in self.outcomes)


@dataclass(frozen=True)
class PostResult:
    """``ok``: every non-async command exited 0 (nothing to run counts as ok)."""

    ok: bool
    outcomes: tuple[HookOutcome, ...] = field(default=())


class Hooks:
    """The hooks of one invocation: configuration, the ``--hook`` flags, the gateway.

    ``env_source`` is the environment the hook environment is taken from (default: the process
    environment, read at each run). ``state_dir`` receives one ``log.jsonl`` record per command
    when set. ``on_group`` is called with the process group id of every hook at launch.
    """

    def __init__(
        self,
        gateway: Gateway,
        config_data: Mapping[str, Any],
        *,
        cli_hooks: Sequence[str] = (),
        env_source: Mapping[str, str] | None = None,
        state_dir: Path | None = None,
        on_group: Callable[[int], None] | None = None,
    ) -> None:
        self.gateway = gateway
        self.config_data = config_data
        self.cli_hooks = tuple(cli_hooks)
        self._env_source = env_source
        self.state_dir = state_dir
        self.on_group = on_group
        self.pass_env: list[str] = list((config_data.get("jobs") or {}).get("pass_env") or [])

    def specs(self, name: str) -> list[HookSpec]:
        return specs_for(self.config_data, name, self.cli_hooks)

    def configured(self, name: str) -> bool:
        return bool(self.specs(name))

    # --- running ------------------------------------------------------------------------------

    def run_pre(self, name: str, payload: Mapping[str, Any]) -> PreResult:
        """Run the commands of a veto-capable hook in order (see the module docstring)."""
        if name not in PRE_HOOKS:
            raise HookError(f"{name!r} is not a pre hook")
        stdin = encode_payload(name, payload)
        outcomes: list[HookOutcome] = []
        ids: list[str] = []
        escalated: HookOutcome | None = None
        for spec in self.specs(name):
            outcome = self._run_one(name, spec, payload, stdin, event_id=None)
            outcomes.append(outcome)
            for decision_id in outcome.decision_ids:
                if decision_id not in ids and len(ids) < MAX_DECISION_IDS:
                    ids.append(decision_id)
            if outcome.escalated:
                escalated = escalated or outcome
            elif not outcome.ok:
                return PreResult(
                    "veto", tuple(outcomes), tuple(ids), vetoed_by=outcome, escalated_by=escalated
                )
        if escalated is not None:
            return PreResult("escalate", tuple(outcomes), tuple(ids), escalated_by=escalated)
        return PreResult("continue", tuple(outcomes), tuple(ids))

    def run_post(self, name: str, payload: Mapping[str, Any], *, final: bool = False) -> PostResult:
        """Run every command of a notification hook. A failed command never stops the others and
        never raises. ``final`` marks the last delivery attempt (its failures log at ``error``).

        ``async: true`` commands run like the others (a command nobody waits for could not be
        bounded or stopped), but their failure does not fail the delivery."""
        if name not in POST_HOOKS:
            raise HookError(f"{name!r} is not a post hook")
        stdin = encode_payload(name, payload)
        event_id = payload["event_id"]
        outcomes = [
            self._run_one(name, spec, payload, stdin, event_id=event_id, final=final)
            for spec in self.specs(name)
        ]
        return PostResult(all(o.ok for o in outcomes if not o.async_), tuple(outcomes))

    def _run_one(
        self,
        name: str,
        spec: HookSpec,
        payload: Mapping[str, Any],
        stdin: str,
        *,
        event_id: str | None,
        final: bool = False,
    ) -> HookOutcome:
        env_source = os.environ if self._env_source is None else self._env_source
        env = hook_env(env_source, self.pass_env, name, str(payload["object_id"]))
        outcome: HookOutcome
        try:
            run = self.gateway.run_hook(
                [SHELL, "-c", spec.cmd],
                stdin=stdin,
                timeout=spec.timeout,
                env=env,
                output_cap=HOOK_OUTPUT_CAP,
                on_group=self.on_group,
            )
        except (OSError, ValueError) as exc:  # the shell cannot start: fail closed
            outcome = HookOutcome(
                hook=name,
                cmd_source=spec.source,
                exit_code=127,
                spawn_error=type(exc).__name__,
                async_=spec.async_,
            )
        else:
            finished = not (run.timed_out or run.output_too_large)
            outcome = HookOutcome(
                hook=name,
                cmd_source=spec.source,
                exit_code=run.exit_code,
                timed_out=run.timed_out,
                output_too_large=run.output_too_large,
                stderr=sanitize_text(run.stderr, body=True, limit=STDERR_LIMIT),
                decision_ids=tuple(decision_ids_of(run.stdout)) if finished else (),
                async_=spec.async_,
                gate_allows=finished and run.exit_code == 0 and gate_allows_of(run.stdout),
            )
        self._log(name, payload, outcome, event_id, final)
        return outcome

    def _log(
        self,
        name: str,
        payload: Mapping[str, Any],
        outcome: HookOutcome,
        event_id: str | None,
        final: bool,
    ) -> None:
        if self.state_dir is None:
            return
        level = "info" if outcome.ok or outcome.escalated else "error" if final else "warn"
        record: dict[str, object] = {
            "event": "hook",
            "level": level,
            "actor": payload["actor"],
            "decision_ids": list(payload["decision_ids"]),
            "hook": name,
            "event_id": event_id,
            "exit": outcome.log_exit,
            "timed_out": outcome.timed_out,
        }
        append_log(self.state_dir, record)
