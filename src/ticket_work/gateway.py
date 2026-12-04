"""Gateway for ticket-work: the single boundary for subprocess and HTTP calls.

Every call to an external program (the sibling awkit tools, git, gh, glab, claude, hooks, ...) goes
through this module, so tests can substitute fakes (``tests/fakebin/``). Commands are always argv
lists, never a shell. Untrusted or agent-generated text goes through ``stdin`` or files, never
through argv or the environment.

The sibling calls are ``Gateway.call``: a per-call timeout (``sync.call_timeout``), the exact child
stopped on expiry, a missing tool reported as ``tool_missing`` with its install command, and any
lower failure wrapped as a ``LowerFailure`` (exit 12 with ``tool``, ``lower_code`` and
``lower_error``, docs/interface.md, Output by exit code and error envelope). A call that writes
needs an ``Attempt`` begun first (``audit.Attempt.begin``), so no write is ever sent unaudited.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import IO, Any, Literal

from .audit import Attempt
from .sanitize import sanitize_text

TOOLS = ("ticketctl", "ticket-queue", "forgectl", "agent-spawn", "jobsctl", "wtctl")
_REPO_URL = "https://github.com/agent-workflow-kit"
# README, Dependencies: the install command named by a ``tool_missing`` error.
INSTALL_COMMANDS: Mapping[str, str] = {
    tool: f"uv tool install git+{_REPO_URL}/{tool}" for tool in TOOLS
}
# docs/interface.md, Lower tool exits: lower exit 12 codes that keep their own code.
PASS_THROUGH_CODES = frozenset(
    {"partial_results", "repo_unresolved", "tool_missing", "tool_too_old", "schema_newer"}
)

# The most output of one call that is read; a child that writes more fails the call.
MAX_OUTPUT_BYTES = 16 * 1024 * 1024
# After SIGTERM the child gets this long before SIGKILL.
STOP_GRACE_SECONDS = 5.0
_MESSAGE_LIMIT = 512
_STDERR_LIMIT = 2048
_REASON_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_LOWER_CODE_LIMIT = 64

# Global flags of the sibling tools that take a value, so the value is never read as a command.
_VALUE_FLAGS = frozenset({"--config", "--site", "--actor", "--decision-id", "--hook"})
# Commands with a subcommand (``sprint add``): the command is both words.
_GROUPS: Mapping[str, frozenset[str]] = {
    "ticketctl": frozenset({"sprint", "sprints", "fields", "attachment", "sites"}),
    "ticket-queue": frozenset({"cron"}),
    "forgectl": frozenset(),
    "agent-spawn": frozenset({"label", "cron"}),
    "jobsctl": frozenset({"label", "cron"}),
    "wtctl": frozenset({"label", "cron", "baseline"}),
}
# Commands that change nothing (checked first). Every other command, and every command this table
# does not know, counts as a write and needs an ``Attempt``. ``--dry-run`` is never a write.
_READ_COMMANDS: Mapping[str, frozenset[tuple[str, ...]]] = {
    "ticketctl": frozenset(
        {
            ("get",),
            ("search",),
            ("whoami",),
            ("transitions",),
            ("comments",),
            ("sites",),
            ("sites", "resolve"),
            ("validate",),
            ("export",),
            ("changelog",),
            ("sprints", "list"),
            ("sprints", "show"),
            ("sprints", "resolve"),
            ("fields", "list"),
            ("fields", "check"),
            ("fields", "types"),
        }
    ),
    "ticket-queue": frozenset(
        {
            ("next",),
            ("claims",),
            ("list",),
            ("show",),
            ("why",),
            ("boards",),
            ("validate",),
            ("export",),
        }
    ),
    "forgectl": frozenset(
        {
            ("prs",),
            ("show",),
            ("whoami",),
            ("snapshot",),
            ("snapshots",),
            ("access",),
            ("ci",),
            ("comments",),
            ("compare",),
            ("diff",),
            ("files",),
            ("poll",),
            ("reviews",),
            ("export",),
        }
    ),
    "agent-spawn": frozenset(
        {("wait",), ("list",), ("show",), ("validate",), ("export",)},
    ),
    "jobsctl": frozenset(
        {("show",), ("list",), ("capacity",), ("queues",), ("validate",), ("export",)}
    ),
    "wtctl": frozenset(
        {("locate",), ("show",), ("list",), ("status",), ("validate",), ("export",)}
    ),
}


class GatewayError(Exception):
    """A misuse of the gateway by ticket-work's own code (a bug: exit 1 ``internal``)."""


class GatewayTimeout(Exception):
    """A call to a program that is not a sibling tool did not finish in time; the exact child was
    stopped."""

    def __init__(self, argv0: str, seconds: float) -> None:
        super().__init__(f"{argv0} did not finish within {seconds:g} seconds")
        self.argv0 = argv0
        self.seconds = seconds


class _TooMuchOutput(Exception):
    pass


class LowerFailure(Exception):
    """A lower tool failed or is missing: exit 12 with ``tool``, ``lower_code``, ``lower_error``.

    ``code`` is the error code of the envelope (``lower_failed``, or one of ``PASS_THROUGH_CODES``
    when the lower tool reported it). ``transient`` is the retry class of the lower exit table
    (a timeout and an unknown failure retry; a missing tool does not).
    """

    exit_code = 12

    def __init__(
        self,
        *,
        code: str,
        message: str,
        tool: str,
        lower_code: str | None = None,
        lower_error: Mapping[str, Any] | None = None,
        reason: str | None = None,
        details: Mapping[str, Any] | None = None,
        transient: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.tool = tool
        self.lower_code = lower_code
        self.lower_error = dict(lower_error) if lower_error is not None else None
        self.reason = reason
        self.details: dict[str, Any] = dict(details or {})
        self.transient = transient

    def envelope(self) -> dict[str, Any]:
        """The error envelope (``schemas/cli/error.json``) for this failure."""
        return {
            "error": {
                "code": self.code,
                "message": self.message,
                "reason": self.reason,
                "details": self.details,
                "tool": self.tool,
                "lower_code": self.lower_code,
                "lower_error": self.lower_error,
                "hook": None,
                "hook_stderr": None,
                "decision_ids": [],
            }
        }


@dataclass(frozen=True)
class RawResult:
    """The outcome of a program that ran to its end."""

    argv: tuple[str, ...]
    exit_code: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class LowerResult(RawResult):
    """The outcome of a sibling call that ran to its end: any exit code, parsed stdout.

    ``data`` is the JSON document on stdout, ``None`` when stdout is empty or not JSON.
    """

    tool: str
    data: Any

    @property
    def error(self) -> Mapping[str, Any] | None:
        """The ``error`` object of an error envelope, or ``None``."""
        if isinstance(self.data, dict):
            error = self.data.get("error")  # pyright: ignore[reportUnknownVariableType]
            if isinstance(error, dict):
                return error  # pyright: ignore[reportUnknownVariableType]
        return None

    def require_object(self) -> dict[str, Any]:
        """The stdout JSON object of a call that must have printed one, else a ``LowerFailure``."""
        if isinstance(self.data, dict):
            return self.data  # pyright: ignore[reportUnknownVariableType]
        raise LowerFailure(
            code="lower_failed",
            message=f"{self.tool} printed no JSON object",
            tool=self.tool,
            details={"cause": "bad_output", "lower_exit": self.exit_code},
            transient=True,
        )

    def failure(self) -> LowerFailure:
        """This result wrapped as a lower failure (generic rule: exit 12). The per-exit table
        (docs/interface.md, Lower tool exits) refines it in its own module."""
        error = self.error
        lower_code: str | None = None
        reason: str | None = None
        lower_error: Mapping[str, Any] | None = None
        if error is not None:
            lower_error = error
            raw_code = error.get("code")
            if isinstance(raw_code, str) and 0 < len(raw_code) <= _LOWER_CODE_LIMIT:
                lower_code = raw_code
            raw_reason = error.get("reason")
            if isinstance(raw_reason, str) and _REASON_RE.fullmatch(raw_reason):
                reason = raw_reason
        passes = self.exit_code == 12 and lower_code in PASS_THROUGH_CODES
        code = lower_code if passes and lower_code is not None else "lower_failed"
        details: dict[str, Any] = {"lower_exit": self.exit_code}
        if error is None and self.stderr.strip():
            details["stderr"] = sanitize_text(self.stderr, limit=_STDERR_LIMIT)
        return LowerFailure(
            code=code,
            message=f"{self.tool} exited {self.exit_code}",
            tool=self.tool,
            lower_code=lower_code,
            lower_error=lower_error,
            reason=reason,
            details=details,
            transient=self.exit_code not in (2, 10, 11, 13, 20, 21),
        )


def parse_call_timeout(value: str) -> float:
    """Seconds of a ``sync.call_timeout`` value (``120s`` or ``2m``; the schema allows 5s-30m)."""
    match = re.fullmatch(r"([1-9][0-9]*)([sm])", value)
    if match is None:
        raise ValueError(f"not a call timeout: {value!r}")
    return float(int(match.group(1)) * (60 if match.group(2) == "m" else 1))


def command_of(tool: str, args: Sequence[str]) -> tuple[str, ...]:
    """The command words of a sibling call: ``("get",)``, ``("sprint", "add")``, ``()`` if none."""
    words: list[str] = []
    skip = False
    for arg in args:
        if skip:
            skip = False
        elif arg in _VALUE_FLAGS:
            skip = True
        elif arg == "--":
            break
        elif not arg.startswith("-"):
            words.append(arg)
            if len(words) == 2 or words[0] not in _GROUPS.get(tool, frozenset()):
                break
    return tuple(words)


def is_write(tool: str, args: Sequence[str]) -> bool:
    """Whether a sibling call can change anything: every command not known to be read-only, and
    any command without ``--dry-run``."""
    if "--dry-run" in args:
        return False
    command = command_of(tool, args)
    if tool == "ticket-queue" and command == ("next",):
        return "--claim" in args
    return command not in _READ_COMMANDS.get(tool, frozenset())


def _stop(proc: subprocess.Popen[bytes], grace: float) -> None:
    """Stop exactly the child ``proc`` started: SIGTERM, then SIGKILL after ``grace`` seconds.
    ``Popen`` polls before it signals, so a reaped and reused PID is never signaled."""
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def _read_capped(handle: IO[bytes]) -> str:
    handle.seek(0)
    data = handle.read(MAX_OUTPUT_BYTES + 1)
    if len(data) > MAX_OUTPUT_BYTES:
        raise _TooMuchOutput
    return data.decode("utf-8", errors="replace")


class Gateway:
    """Runs external programs. ``tools`` maps a sibling name to its executable (default: its own
    name, looked up on the child's PATH); ``call_timeout`` is ``sync.call_timeout`` in seconds."""

    def __init__(
        self,
        *,
        tools: Mapping[str, str] | None = None,
        call_timeout: float = 120.0,
        env: Mapping[str, str] | None = None,
        stop_grace: float = STOP_GRACE_SECONDS,
    ) -> None:
        self.tools: dict[str, str] = {tool: tool for tool in TOOLS}
        if tools:
            self.tools.update(tools)
        self.call_timeout = call_timeout
        self.env = dict(env) if env is not None else None
        self.stop_grace = stop_grace

    @classmethod
    def from_config(
        cls, data: Mapping[str, Any], *, env: Mapping[str, str] | None = None
    ) -> Gateway:
        """A gateway for a resolved configuration (``Config.data``): ``tools.*`` and
        ``sync.call_timeout``."""
        return cls(
            tools=data.get("tools") or {},
            call_timeout=parse_call_timeout(data["sync"]["call_timeout"]),
            env=env,
        )

    # --- programs that are not siblings -------------------------------------------------------

    def run(
        self,
        argv: Sequence[str],
        *,
        stdin: str | None = None,
        timeout: float | None = None,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> RawResult:
        """Run ``argv`` without a shell. ``FileNotFoundError`` when the program is not found,
        ``GatewayTimeout`` after ``timeout`` seconds (the exact child is stopped)."""
        if not argv:
            raise GatewayError("an empty argv")
        child_env = self.env if env is None else dict(env)
        path = child_env.get("PATH") if child_env is not None else None
        found = shutil.which(argv[0], path=path)
        if found is None:
            raise FileNotFoundError(argv[0])
        try:
            code, out, err = self._spawn([found, *argv[1:]], stdin, timeout, cwd, child_env)
        except subprocess.TimeoutExpired as exc:
            raise GatewayTimeout(argv[0], exc.timeout) from exc
        except _TooMuchOutput as exc:
            raise GatewayError(f"{argv[0]} wrote more than {MAX_OUTPUT_BYTES} bytes") from exc
        return RawResult(argv=tuple(argv), exit_code=code, stdout=out, stderr=err)

    # --- sibling tools ------------------------------------------------------------------------

    def call(
        self,
        tool: str,
        args: Sequence[str],
        *,
        stdin: str | None = None,
        timeout: float | None | Literal["default"] = "default",
        attempt: Attempt | None = None,
        check: bool = True,
        ok_exits: Collection[int] = (0,),
        cwd: str | None = None,
    ) -> LowerResult:
        """Call a sibling tool with ``args`` (never ticket text: that goes in ``stdin`` or files).

        A write (``is_write``) needs ``attempt``, begun and not finished; the caller finishes it.
        With ``check`` a result whose exit is not in ``ok_exits`` raises its ``failure()``;
        without it every exit comes back for the caller's own mapping. A missing tool, a timeout,
        a spawn error and oversized output always raise ``LowerFailure``.
        """
        if tool not in TOOLS:
            raise GatewayError(f"unknown tool {tool!r}")
        if is_write(tool, args) and (attempt is None or attempt.finished):
            raise GatewayError(
                f"{tool} {' '.join(command_of(tool, args))} writes: begin an Attempt first"
            )
        child_env = self.env
        path = child_env.get("PATH") if child_env is not None else None
        found = shutil.which(self.tools[tool], path=path)
        if found is None:
            raise self._missing(tool)
        seconds = self.call_timeout if timeout == "default" else timeout
        argv = [found, *args]
        try:
            code, out, err = self._spawn(argv, stdin, seconds, cwd, child_env)
        except subprocess.TimeoutExpired as exc:
            raise LowerFailure(
                code="lower_failed",
                message=f"{tool} did not finish within {exc.timeout:g} seconds",
                tool=tool,
                details={"cause": "timeout", "timeout_seconds": exc.timeout},
                transient=True,
            ) from exc
        except _TooMuchOutput as exc:
            raise LowerFailure(
                code="lower_failed",
                message=f"{tool} wrote more than {MAX_OUTPUT_BYTES} bytes",
                tool=tool,
                details={"cause": "output_too_large"},
                transient=True,
            ) from exc
        except (FileNotFoundError, PermissionError, NotADirectoryError) as exc:
            raise self._missing(tool) from exc
        except OSError as exc:
            raise LowerFailure(
                code="lower_failed",
                message=f"{tool} could not be started",
                tool=tool,
                details={"cause": "spawn_failed", "errno": exc.errno},
                transient=True,
            ) from exc
        result = LowerResult(
            argv=tuple(argv),
            exit_code=code,
            stdout=out,
            stderr=err,
            tool=tool,
            data=_parse_json(out),
        )
        if check and code not in ok_exits:
            raise result.failure()
        return result

    def _missing(self, tool: str) -> LowerFailure:
        install = INSTALL_COMMANDS[tool]
        return LowerFailure(
            code="tool_missing",
            message=f"{tool} is not installed or not executable; install it with: {install}",
            tool=tool,
            details={"install": install, "executable": sanitize_text(self.tools[tool], limit=256)},
        )

    def _spawn(
        self,
        argv: Sequence[str],
        stdin: str | None,
        timeout: float | None,
        cwd: str | None,
        env: Mapping[str, str] | None,
    ) -> tuple[int, str, str]:
        """Start ``argv`` (no shell) and wait for it. stdin, stdout and stderr are unnamed
        temporary files, so the wait is a plain timed wait (no pipe to fill, no reader thread) and
        the output is read after the child ended, capped. On timeout, or any exception while
        waiting (an interrupt included), exactly the child this call started is stopped."""
        with (
            tempfile.TemporaryFile() as out,
            tempfile.TemporaryFile() as err,
            tempfile.TemporaryFile() as inp,
        ):
            stdin_arg: int | IO[bytes] = subprocess.DEVNULL
            if stdin is not None:
                inp.write(stdin.encode("utf-8"))
                inp.flush()
                inp.seek(0)
                stdin_arg = inp
            proc = subprocess.Popen(
                list(argv),
                stdin=stdin_arg,
                stdout=out,
                stderr=err,
                cwd=cwd,
                env=dict(env) if env is not None else None,
                shell=False,
                close_fds=True,
            )
            try:
                code = proc.wait(timeout=timeout)
            except BaseException:
                _stop(proc, self.stop_grace)
                raise
            return code, _read_capped(out), _read_capped(err)


def _parse_json(text: str) -> Any:
    if not text.strip():
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None
