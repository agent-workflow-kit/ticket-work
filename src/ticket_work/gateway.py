"""Gateway for ticket-work: the single boundary for subprocess and HTTP calls.

Every call to an external program (the sibling awkit tools, git, gh, glab, claude, hooks, ...) goes
through this module, so tests can substitute fakes (``tests/fakebin/``). Commands are always argv
lists, never a shell. Untrusted or agent-generated text goes through ``stdin`` or files, never
through argv or the environment.

The sibling calls are ``Gateway.call``: a per-call timeout (``sync.call_timeout``), the exact child
stopped on expiry, a missing tool reported as ``tool_missing`` with its install command, and any
lower failure wrapped as a ``LowerFailure`` (exit 12 with ``tool``, ``lower_code`` and
``lower_error``, docs/interface.md, Output by exit code and error envelope). A call that writes
needs an ``Attempt`` begun first (``audit.Attempt.begin``), so no write is ever sent unaudited;
the one exception is ``unaudited_locate``, which lets exactly ``wtctl locate`` run without an
attempt (it changes no ticket and no pull request, ``validate --probe`` makes it). Every sibling
runs in its own session, and on a timeout, oversized output or interrupt the whole process group
is stopped, so a grandchild is not left behind.
"""

from __future__ import annotations

import errno
import json
import math
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import termios
import time
from collections.abc import Callable, Collection, Mapping, Sequence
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
# A hook's stdout and stderr are each read up to this many bytes; more stops the hook.
HOOK_OUTPUT_CAP = 256 * 1024
_MESSAGE_LIMIT = 512
_STDERR_LIMIT = 2048
# How often the wait of a running child looks at its output sizes.
_POLL_SECONDS = 0.02
_FIRST_POLL_SECONDS = 0.001  # a call waits this long first, then doubles up to _POLL_SECONDS
_KILL_WAIT_SECONDS = 2.0  # how long a group that was sent SIGKILL is waited for
_LOST_STATUS = 255  # the exit code recorded when a reap lost the real status
_REASON_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_LOWER_CODE_LIMIT = 64
_LOWER_CODE_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
# Limits of the lower error object that is copied into our own envelope.
_ERROR_DEPTH = 6
_ERROR_ITEMS = 64
_ERROR_STRING = 1024
_ERROR_BYTES = 16 * 1024

# Global flags of the sibling tools that take a value, so the value is never read as a command
# (each sibling's docs/interface.md, Global flags).
_VALUE_FLAGS = frozenset(
    {"--config", "--site", "--actor", "--decision-id", "--hook", "--timeout", "--expect-plan"}
)
# Commands with a subcommand (``sprint add``): the command is both words. Sources: ticketctl
# ``sprint``/``sprints``/``fields``/``sites``/``link``; ``label``, ``cron`` and ``baseline`` of the
# others. ``attachment-add`` is one hyphenated command, not a group.
_GROUPS: Mapping[str, frozenset[str]] = {
    "ticketctl": frozenset({"sprint", "sprints", "fields", "sites", "link"}),
    "ticket-queue": frozenset({"cron"}),
    "forgectl": frozenset(),
    "agent-spawn": frozenset({"label", "cron"}),
    "jobsctl": frozenset({"label", "cron"}),
    "wtctl": frozenset({"label", "cron", "baseline"}),
}
# Commands that change nothing (checked first). Every other command, and every command this table
# does not know, counts as a write and needs an ``Attempt``. ``wtctl locate`` is not here: it may
# auto-clone (wtctl docs/interface.md, locate).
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
        {("show",), ("list",), ("wait",), ("capacity",), ("queues",), ("validate",), ("export",)}
    ),
    "wtctl": frozenset({("show",), ("list",), ("status",), ("validate",), ("export",)}),
}
# Write commands that accept ``--dry-run`` (each sibling's docs/interface.md: ticketctl Global
# flags and Write flow; ticket-queue Commands; forgectl Global flags and the write commands;
# agent-spawn Global flags; jobsctl Commands; wtctl Check order, Dry runs). A write command that
# is not listed here stays a write with ``--dry-run`` (the sibling rejects the flag). ``wtctl
# locate`` is deliberately absent, and so is ``ticket-queue next`` (``--claim`` is judged apart).
_CRON = (("cron", "install"), ("cron", "uninstall"))
_DRY_RUN_COMMANDS: Mapping[str, frozenset[tuple[str, ...]]] = {
    "ticketctl": frozenset(
        {
            ("transition",),
            ("comment",),
            ("comment-edit",),
            ("comment-delete",),
            ("attachment-add",),
            ("create",),
            ("update",),
            ("sprint", "add"),
            ("sprint", "remove"),
            ("sprint", "add-many"),
            ("sprint", "remove-many"),
            ("link", "add"),
            ("link", "remove"),
            ("resolution-backfill",),
        }
    ),
    "ticket-queue": frozenset(
        {
            ("refresh",),
            ("claim",),
            ("release",),
            ("pin",),
            ("unpin",),
            ("move",),
            ("skip",),
            ("unskip",),
            ("rerank",),
            ("prune",),
            *_CRON,
        }
    ),
    "forgectl": frozenset(
        {
            ("merge",),
            ("review",),
            ("comment",),
            ("reply",),
            ("resolve",),
            ("unresolve",),
            ("approve",),
        }
    ),
    "agent-spawn": frozenset(
        {
            ("launch",),
            ("resume",),
            ("label", "add"),
            ("label", "remove"),
            ("stop",),
            ("teardown",),
            ("prune",),
            ("reconcile",),
            *_CRON,
        }
    ),
    "jobsctl": frozenset(
        {
            ("add",),
            ("move",),
            ("pin",),
            ("unpin",),
            ("priority",),
            ("hold",),
            ("release",),
            ("resolve",),
            ("cancel",),
            ("retry",),
            ("label", "add"),
            ("label", "remove"),
            ("prune",),
            ("reconcile",),
            *_CRON,
        }
    ),
    "wtctl": frozenset(
        {
            ("create",),
            ("bootstrap",),
            ("extract",),
            ("baseline", "accept"),
            ("adopt",),
            ("forget",),
            ("label", "add"),
            ("label", "remove"),
            ("clone",),
            ("reconcile",),
            ("prune",),
            ("remove",),
            *_CRON,
        }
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


class _CwdMissing(Exception):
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
class HookRun:
    """The outcome of a hook that was started in its own process group (``Gateway.run_hook``).

    ``exit_code`` is the leader's return code (negative: killed by that signal); ``timed_out`` and
    ``output_too_large`` say why the group was stopped. ``pgid`` is the group the gateway created.
    ``stdout`` and ``stderr`` hold at most the output cap, as read.
    """

    argv: tuple[str, ...]
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool
    output_too_large: bool
    pgid: int
    cancelled: bool = False


@dataclass(frozen=True)
class TerminalRun:
    """The outcome of a child that ran on the human's terminal (``Gateway.run_terminal``).

    ``exit_code`` is the leader's code, None when a signal killed it (``term_signal`` says which).
    ``interrupted`` is the signal that reached this process while the child ran: the child's group
    was stopped (the signal forwarded, SIGKILL after the grace) and no pause line was shown.
    ``pgid`` is the group the gateway created for the child.
    """

    exit_code: int | None
    term_signal: int | None
    interrupted: int | None
    pgid: int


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
        details: dict[str, Any] = {"lower_exit": self.exit_code}
        if error is not None:
            lower_error = _clean_error(error)
            raw_code = error.get("code")
            if isinstance(raw_code, str) and _LOWER_CODE_RE.fullmatch(raw_code):
                lower_code = raw_code
            elif raw_code is not None:
                details["lower_code_raw"] = sanitize_text(
                    raw_code if isinstance(raw_code, str) else repr(raw_code),
                    limit=_LOWER_CODE_LIMIT,
                )
            raw_reason = error.get("reason")
            if isinstance(raw_reason, str) and _REASON_RE.fullmatch(raw_reason):
                reason = raw_reason
        passes = self.exit_code == 12 and lower_code in PASS_THROUGH_CODES
        code = lower_code if passes and lower_code is not None else "lower_failed"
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


def _clean_value(value: Any, depth: int) -> Any:
    """``value`` with every string sanitized and bounded, containers cut to ``_ERROR_ITEMS``
    entries and ``_ERROR_DEPTH`` levels, and no non-finite number (JSON has none)."""
    if isinstance(value, str):
        return sanitize_text(value, limit=_ERROR_STRING)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if value is None or isinstance(value, (bool, int)):
        return value
    if depth >= _ERROR_DEPTH:
        return None
    if isinstance(value, dict):
        items = list(value.items())[:_ERROR_ITEMS]  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
        return {
            sanitize_text(str(k), limit=_LOWER_CODE_LIMIT * 2): _clean_value(v, depth + 1)
            for k, v in items  # pyright: ignore[reportUnknownVariableType]
        }
    if isinstance(value, list):
        return [_clean_value(v, depth + 1) for v in value[:_ERROR_ITEMS]]  # pyright: ignore[reportUnknownVariableType]
    return None


def _clean_error(error: Mapping[str, Any]) -> dict[str, Any]:
    """The lower tool's error object made safe to embed: sanitized, bounded in depth, width and
    total size (a larger one is replaced by a marker)."""
    cleaned = _clean_value(dict(error), 0)
    if len(json.dumps(cleaned)) > _ERROR_BYTES:
        return {"truncated": True}
    return cleaned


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


def _own_flags(args: Sequence[str]) -> frozenset[str]:
    """The flags of the sibling itself: those before a ``--`` separator (what follows is another
    program's argv) and not the value of a value flag (``--actor --dry-run`` names an actor)."""
    flags: set[str] = set()
    skip = False
    for arg in args:
        if skip:
            skip = False
        elif arg == "--":
            break
        elif arg in _VALUE_FLAGS:
            skip = True
        elif arg.startswith("-"):
            flags.add(arg)
    return frozenset(flags)


def is_write(tool: str, args: Sequence[str]) -> bool:
    """Whether a sibling call can change anything: every command not known to be read-only,
    except a command that supports ``--dry-run`` and is given it (the flag counts only before
    a ``--`` separator)."""
    command = command_of(tool, args)
    flags = _own_flags(args)
    if command == () and list(args) == ["--version"]:
        return False  # ``<tool> --version`` alone prints the version and nothing else
    if tool == "ticket-queue" and command == ("next",):
        return "--claim" in flags and "--dry-run" not in flags
    if command in _READ_COMMANDS.get(tool, frozenset()):
        return False
    return not ("--dry-run" in flags and command in _DRY_RUN_COMMANDS.get(tool, frozenset()))


def _signal_group(pgid: int, sig: int) -> None:
    """Signal the process group ``pgid``, which this module created (``start_new_session``).
    Only ever called while the group leader is not yet reaped, so the id cannot have been reused."""
    if pgid <= 1 or pgid == os.getpgrp():
        return  # never a group this module did not create: 0 is our own group, 1 is init's
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def _reap(proc: subprocess.Popen[bytes], flags: int) -> bool:
    """Reap the leader ``proc`` with ``os.waitpid(flags)`` and record its exit code; whether it is
    reaped. This is ``Popen.wait`` without ``Popen._waitpid_lock``: a SIGTERM/SIGHUP handler that
    raises can interrupt ``Popen.wait(timeout)`` or ``Popen.poll`` between taking that lock and
    the ``try`` that releases it, and the lock then stays held for good, so the ``proc.wait()`` of
    the cleanup would block forever (a hung unwind, found on CPython 3.13)."""
    if proc.returncode is not None:
        return True
    try:
        pid, status = os.waitpid(proc.pid, flags)
    except ChildProcessError:  # reaped already (by an interrupted earlier call)
        if proc.returncode is None:
            proc.returncode = _LOST_STATUS  # the real status is gone: never report a success
        return True
    if pid == 0:
        return False
    proc.returncode = os.waitstatus_to_exitcode(status)
    return True


def _leader_exited(proc: subprocess.Popen[bytes]) -> bool:
    """Whether the leader ``proc`` has exited. Where ``waitid`` exists (Linux) the child is not
    reaped, so its pid and group id stay reserved until ``_reap``. Elsewhere (macOS has no
    ``waitid``) this reaps; a group signal after that could in theory reach a reused group id,
    which needs the whole pid space to wrap within the call."""
    if not hasattr(os, "waitid"):
        return _reap(proc, os.WNOHANG)
    try:
        return os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
    except ChildProcessError:
        return True


def _stop_group(proc: subprocess.Popen[bytes], pgid: int, grace: float, *, polite: bool) -> None:
    """Stop the process group ``pgid`` of the hook ``proc`` started, then reap the leader.

    ``polite``: SIGTERM first and wait up to ``grace`` seconds for the leader; otherwise (the
    leader exited by itself, only stragglers can be left) SIGKILL at once. The group is always
    SIGKILLed before the leader is reaped, so a straggler that ignored SIGTERM or a grandchild of
    the leader never survives. The group id is the one recorded at launch; nothing is found by
    name or pattern. A second interrupt while stopping is retried; it re-raises afterwards."""
    try:
        if polite and not _leader_exited(proc):
            _signal_group(pgid, signal.SIGTERM)
            deadline = time.monotonic() + grace
            while time.monotonic() < deadline and not _leader_exited(proc):
                time.sleep(_POLL_SECONDS)
    finally:
        pending: BaseException | None = None
        for _ in range(10):
            try:
                _signal_group(pgid, signal.SIGKILL)
                _reap(proc, 0)
                break
            except BaseException as interrupt:  # an interrupt: finish the reap, then re-raise it
                if pending is None:
                    pending = interrupt
                continue
        if pending is not None:
            raise pending


def _tty_write(fd: int, text: str) -> None:
    """Write ``text`` to the terminal; a terminal that is gone is not an error here."""
    data = text.encode("utf-8", errors="replace")
    try:
        while data:
            data = data[os.write(fd, data) :]
    except OSError:
        pass


def _hand_over(fd: int, pgid: int) -> None:
    """Make the child's group the terminal's foreground group and continue it (it may have been
    stopped by a read from the background before it was foreground). The caller ignores SIGTTOU
    and SIGTTIN, so a background caller is not stopped by ``tcsetpgrp``."""
    try:
        os.tcsetpgrp(fd, pgid)
    except OSError:  # the terminal is gone, or the group ended: the wait finds out
        pass
    _signal_group(pgid, signal.SIGCONT)


def _stop_stragglers(pgid: int, grace: float) -> None:
    """After the leader of the group ``pgid`` was reaped: stop what is left of the group, SIGTERM
    first and SIGKILL after ``grace`` seconds. Nothing is signaled when the group is empty: while
    any member lives the kernel cannot give its group id to a new process, an empty group answers
    ``ESRCH``, and a reused id would need a whole wrap of the pid space inside the grace window and
    the new process to become a group leader."""
    if pgid <= 1 or pgid == os.getpgrp():
        return
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except (ProcessLookupError, PermissionError):
            return
        time.sleep(_POLL_SECONDS)
    _signal_group(pgid, signal.SIGKILL)
    _wait_group_gone(pgid)


def _wait_group_gone(pgid: int) -> None:
    """Wait (a bounded time) until no process is left in the group ``pgid``: a SIGKILL acts at
    once, but not instantly."""
    if pgid <= 1 or pgid == os.getpgrp():
        return
    deadline = time.monotonic() + _KILL_WAIT_SECONDS
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except (ProcessLookupError, PermissionError):
            return
        time.sleep(_POLL_SECONDS)


def _restore(fd: int, snapshot: list[Any], when: int) -> None:
    try:
        termios.tcsetattr(fd, when, snapshot)
    except (termios.error, OSError):
        pass


def _output_on(fd: int) -> None:
    """Restart output that a Ctrl-S (XOFF) typed while the child ran has stopped: anything that
    writes to the terminal or waits for its output to drain would block for good, and a signal does
    not end such a call (Python restarts it). ``tcflow(TCOON)`` ends a stop that ``TCOOFF`` made
    (and every stop on BSD); on Linux a stop by the XOFF character ends only with the start
    character or when ``IXON`` is cleared, so it is cleared for a moment and put back as it was."""
    try:
        termios.tcflow(fd, termios.TCOON)
    except (termios.error, OSError):
        pass
    try:
        current = termios.tcgetattr(fd)
        if current[0] & termios.IXON:
            plain = list(current)
            plain[0] = current[0] & ~termios.IXON
            termios.tcsetattr(fd, termios.TCSANOW, plain)
            termios.tcsetattr(fd, termios.TCSANOW, current)
    except (termios.error, OSError):
        pass


def _tty_gone(fd: int) -> bool:
    """Whether the terminal was hung up: asking it for its foreground group fails (``EIO`` once it
    is hung up, ``ENOTTY`` once the process lost it as its controlling terminal)."""
    try:
        os.tcgetpgrp(fd)
    except OSError as exc:
        return exc.errno in (errno.EIO, errno.ENOTTY)
    return False


def _reclaim(fd: int, snapshot: list[Any]) -> None:
    """Take the terminal back after the child: output is started again, this process's group is the
    foreground group again, typeahead is discarded before anything is printed, and the snapshot is
    applied at once (never waiting for output to drain), so the pause line is read in the mode the
    screen left."""
    _output_on(fd)
    try:
        os.tcsetpgrp(fd, os.getpgrp())
    except OSError:
        pass
    try:
        termios.tcflush(fd, termios.TCIFLUSH)
    except (termios.error, OSError):
        pass
    _restore(fd, snapshot, termios.TCSANOW)


def _await_enter(fd: int, pending_signal: Callable[[], int | None]) -> None:
    """Wait for a line end on the terminal. A signal, a hangup or the end of input ends the wait.
    The descriptor is read without blocking: ``select`` may report a terminal readable when no byte
    is there (seen on macOS), and a blocking read would then never look at the signals again."""
    try:
        was_blocking = os.get_blocking(fd)
        os.set_blocking(fd, False)
    except OSError:
        return
    try:
        while pending_signal() is None:
            try:
                ready, _, _ = select.select([fd], [], [], 0.1)
                if not ready:
                    continue
                data = os.read(fd, 256)
            except BlockingIOError:  # ready without data: look at the signals, then ask again
                time.sleep(_POLL_SECONDS)
                continue
            except (OSError, ValueError):
                return
            if not data or b"\n" in data or b"\r" in data:
                return
    finally:
        try:
            os.set_blocking(fd, was_blocking)
        except OSError:
            pass


def _over_cap(outputs: Sequence[IO[bytes]], cap: int) -> bool:
    return any(os.fstat(handle.fileno()).st_size > cap for handle in outputs)


def _wait_group(
    proc: subprocess.Popen[bytes],
    timeout: float | None,
    outputs: Sequence[IO[bytes]],
    cap: int,
    cancel: Callable[[], bool] | None = None,
) -> str:
    """Wait for the leader of a hook group: ``exited``, ``timeout``, ``too_large`` or
    ``cancelled`` (``cancel()`` turned true)."""
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        if _leader_exited(proc):
            return "exited"
        if cancel is not None and cancel():
            return "cancelled"
        if _over_cap(outputs, cap):
            return "too_large"
        if deadline is not None and time.monotonic() >= deadline:
            return "timeout"
        time.sleep(
            _POLL_SECONDS
            if deadline is None
            else min(_POLL_SECONDS, max(deadline - time.monotonic(), 0.0))
        )


def _read_head(handle: IO[bytes], cap: int) -> str:
    handle.seek(0)
    return handle.read(cap).decode("utf-8", errors="replace")


def _read_capped(handle: IO[bytes]) -> str:
    handle.seek(0)
    data = handle.read(MAX_OUTPUT_BYTES + 1)
    if len(data) > MAX_OUTPUT_BYTES:
        raise _TooMuchOutput
    return data.decode("utf-8", errors="replace")


def _find_executable(name: str, path: str | None) -> str | None:
    """The absolute path of the program ``name``, or ``None``. A name with a slash is made
    absolute against this process's cwd (never the child's); a bare name is searched only in the
    absolute entries of ``path`` (default: this process's PATH), so an empty or relative entry
    never runs a program planted in the child's cwd."""
    if os.sep in name:
        candidate = os.path.abspath(name)
        return candidate if os.path.isfile(candidate) and os.access(candidate, os.X_OK) else None
    search = os.environ.get("PATH", os.defpath) if path is None else path
    absolute = os.pathsep.join(e for e in search.split(os.pathsep) if e and os.path.isabs(e))
    found = shutil.which(name, path=absolute) if absolute else None
    return os.path.abspath(found) if found is not None else None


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
        self_command: Sequence[str] | None = None,
    ) -> None:
        self.self_command: tuple[str, ...] = (
            tuple(self_command) if self_command else (sys.executable, "-P", "-m", "ticket_work")
        )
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
        found = _find_executable(argv[0], path)
        if found is None:
            raise FileNotFoundError(argv[0])
        try:
            code, out, err = self._spawn([found, *argv[1:]], stdin, timeout, cwd, child_env)
        except subprocess.TimeoutExpired as exc:
            raise GatewayTimeout(argv[0], exc.timeout) from exc
        except _TooMuchOutput as exc:
            raise GatewayError(f"{argv[0]} wrote more than {MAX_OUTPUT_BYTES} bytes") from exc
        except _CwdMissing as exc:
            raise GatewayError(f"cwd_missing: {cwd!r} is not a directory") from exc
        return RawResult(argv=tuple(argv), exit_code=code, stdout=out, stderr=err)

    def run_hook(
        self,
        argv: Sequence[str],
        *,
        stdin: str | None,
        timeout: float,
        env: Mapping[str, str],
        cwd: str | None = None,
        output_cap: int = HOOK_OUTPUT_CAP,
        on_group: Callable[[int], None] | None = None,
        cancel: Callable[[], bool] | None = None,
    ) -> HookRun:
        """Run a hook in its own process group (a new session, so the group id is the child's pid).

        ``stdin`` is the payload; ``env`` is the whole child environment. ``on_group`` is called
        with the group id right after the launch. After ``timeout`` seconds, or when stdout or
        stderr passes ``output_cap`` bytes, exactly that group is stopped: after a timeout SIGTERM
        and, after the stop grace, SIGKILL; past the output cap SIGKILL at once (a writer must not
        get a grace period). The group is also killed when the leader exits by itself, so no
        process is left in the hook's process group after the call (a process that left the group
        with ``setsid`` is out of reach). A leader that exited with more than ``output_cap`` bytes
        on either stream counts as ``output_too_large`` too. ``stdin`` ``None`` is ``/dev/null``.
        ``cancel`` is polled while waiting; once it is true the group is stopped as after a
        timeout (``cancelled``). ``FileNotFoundError`` when the program is not found."""
        if not argv:
            raise GatewayError("an empty argv")
        found = _find_executable(argv[0], env.get("PATH"))
        if found is None:
            raise FileNotFoundError(argv[0])
        if cwd is not None and not os.path.isdir(cwd):
            raise GatewayError(f"cwd_missing: {cwd!r} is not a directory")
        full = [found, *argv[1:]]
        with (
            tempfile.TemporaryFile() as out,
            tempfile.TemporaryFile() as err,
            tempfile.TemporaryFile() as inp,
        ):
            stdin_arg: int | IO[bytes] = subprocess.DEVNULL
            if stdin is not None:
                inp.write(stdin.encode("utf-8", errors="replace"))
                inp.flush()
                inp.seek(0)
                stdin_arg = inp
            pgid = 0
            proc: subprocess.Popen[bytes] | None = None
            polite = True
            state = "exited"
            try:
                proc = subprocess.Popen(
                    full,
                    stdin=stdin_arg,
                    stdout=out,
                    stderr=err,
                    cwd=cwd,
                    env=dict(env),
                    shell=False,
                    close_fds=True,
                    start_new_session=True,
                )
                pgid = proc.pid
                # A SIGTERM/SIGHUP handler (cli._stop_children_on_signal) unwinds the stack with
                # SystemExit, so the handler below stops this group; a SIGKILL cannot be handled.
                if on_group is not None:
                    on_group(pgid)
                state = _wait_group(proc, timeout, (out, err), output_cap, cancel)
                # Only a timeout or a cancel is stopped politely: a writer that passed the cap is
                # killed at once (a SIGTERM grace would let it keep writing), and an exited leader
                # leaves only stragglers.
                polite = state in ("timeout", "cancelled")
            except BaseException:
                # Once the process exists, any failure (an interrupt included) kills its group.
                if proc is not None:
                    # start_new_session makes the pid the group id; pgid may not be assigned yet.
                    _stop_group(proc, proc.pid, self.stop_grace, polite=True)
                raise
            assert proc is not None  # the launch above did not raise
            _stop_group(proc, pgid, self.stop_grace, polite=polite)
            if state == "exited" and _over_cap((out, err), output_cap):
                # The leader (or a straggler) wrote past the cap between two polls.
                state = "too_large"
            return HookRun(
                argv=tuple(argv),
                exit_code=proc.returncode,
                stdout=_read_head(out, output_cap),
                stderr=_read_head(err, output_cap),
                timed_out=state == "timeout",
                output_too_large=state == "too_large",
                pgid=pgid,
                cancelled=state == "cancelled",
            )

    def run_self(
        self,
        args: Sequence[str],
        *,
        stdin: str | None,
        timeout: float,
        env: Mapping[str, str],
        output_cap: int,
        cancel: Callable[[], bool] | None = None,
        on_group: Callable[[int], None] | None = None,
    ) -> HookRun:
        """Run this tool itself as a captured child: ``<python> -P -m ticket_work <args>`` in its
        own process group and session (no terminal), standard input ``/dev/null`` or ``stdin``,
        output captured up to ``output_cap`` bytes per stream, the whole of ``env`` explicit, no
        shell. ``args`` are built by the caller from a closed set (``browse.actions``); this
        entry adds nothing to them. Stopped by group on a timeout, the cap or ``cancel``."""
        argv = [*self.self_command, *args]
        return self.run_hook(
            argv,
            stdin=stdin,
            timeout=timeout,
            env=env,
            output_cap=output_cap,
            on_group=on_group,
            cancel=cancel,
        )

    def run_self_terminal(
        self,
        args: Sequence[str],
        *,
        env: Mapping[str, str],
        label: str,
        notice: str,
        pending_signal: Callable[[], int | None],
    ) -> TerminalRun:
        """Run this tool itself on the human's terminal: ``<python> -P -m ticket_work <args>``
        through ``run_terminal``. The one entry of the terminal children of ``browse``; the
        captured one is ``run_self``. ``args`` come from a closed set built by
        ``browse.actions``."""
        return self.run_terminal(
            [*self.self_command, *args],
            env=env,
            label=label,
            notice=notice,
            pending_signal=pending_signal,
        )

    def run_terminal(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str],
        label: str,
        notice: str,
        pending_signal: Callable[[], int | None],
    ) -> TerminalRun:
        """Run ``argv`` on the controlling terminal (``/dev/tty``) and wait for it.

        The child starts in its own process group in this process's session (never a new session:
        it must keep the human's terminal), with standard input, output and error on ``/dev/tty``,
        the whole of ``env`` explicit and no shell. This process makes the child's group the
        terminal's foreground group with ``tcsetpgrp`` (``SIGTTOU`` and ``SIGTTIN`` ignored
        meanwhile, never inherited) and sends it ``SIGCONT``; a child that stops itself is made
        foreground again and continued, and the wait is for the child, never for a key. Typeahead
        is discarded (``tcflush``) before the child starts and again right after it ends, before
        anything is printed. ``notice`` is printed first, one line.

        ``pending_signal`` is polled while waiting: a signal it reports is forwarded to the child's
        group (``SIGCONT`` after it), the group gets ``stop_grace`` seconds and then ``SIGKILL``,
        and the call returns with ``interrupted`` set and no pause line. When the leader has ended
        the rest of its group is stopped (``SIGTERM``, then ``SIGKILL`` after the grace). At the
        end this process is the foreground group again, the terminal attributes are the snapshot
        taken before the child started, and unless interrupted ``[label exited N] press enter to
        return`` was shown and an Enter awaited (on end of input the wait ends). A hangup of the
        terminal, found while the child runs or at the pause line, is treated as ``SIGHUP``
        whether or not this process was signaled: ``interrupted`` is ``SIGHUP``.
        ``FileNotFoundError`` when the program is not found, ``GatewayError`` without a terminal
        or off the main thread."""
        if not argv:
            raise GatewayError("an empty argv")
        found = _find_executable(argv[0], env.get("PATH"))
        if found is None:
            raise FileNotFoundError(argv[0])
        try:
            fd = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY | os.O_CLOEXEC)
        except OSError as exc:
            raise GatewayError(f"no terminal: {exc.strerror}") from exc
        try:
            if not os.isatty(fd):
                raise GatewayError("no terminal: /dev/tty is not a terminal")
            return self._terminal_session(
                fd, [found, *argv[1:]], env, label, notice, pending_signal
            )
        finally:
            os.close(fd)

    def _terminal_session(
        self,
        fd: int,
        argv: Sequence[str],
        env: Mapping[str, str],
        label: str,
        notice: str,
        pending_signal: Callable[[], int | None],
    ) -> TerminalRun:
        try:
            snapshot = termios.tcgetattr(fd)
            termios.tcflush(fd, termios.TCIFLUSH)
        except termios.error as exc:
            raise GatewayError(f"no terminal: {exc}") from exc
        earlier = pending_signal()
        if earlier is not None:  # a signal came before the start: nothing is started
            return TerminalRun(None, None, earlier, 0)
        _output_on(fd)
        _tty_write(fd, notice + "\n")
        saved: dict[int, Any] = {}
        pgid = 0
        proc: subprocess.Popen[bytes] | None = None
        interrupted: int | None = None
        try:
            proc = subprocess.Popen(
                list(argv),
                stdin=fd,
                stdout=fd,
                stderr=fd,
                env=dict(env),
                shell=False,
                close_fds=True,
                process_group=0,  # its own group, the same session
            )
            pgid = proc.pid
            try:  # after the start, so the child does not inherit the ignore
                for name in ("SIGTTOU", "SIGTTIN"):
                    saved[getattr(signal, name)] = signal.signal(
                        getattr(signal, name), signal.SIG_IGN
                    )
            except ValueError as exc:  # not the main thread
                raise GatewayError("a terminal child needs the main thread") from exc
            _hand_over(fd, pgid)
            interrupted = self._wait_terminal(proc, pgid, fd, pending_signal)
            if interrupted is None:
                _stop_stragglers(pgid, self.stop_grace)
        except BaseException:
            if proc is not None:  # any failure, an interrupt included, ends the child's group
                _stop_group(proc, proc.pid, self.stop_grace, polite=True)
            raise
        finally:
            _reclaim(fd, snapshot)
            for signum, old in saved.items():
                signal.signal(signum, old)
        assert proc is not None
        code = proc.returncode
        killed = -code if code is not None and code < 0 else None
        exit_code = None if killed is not None else code
        if interrupted is None:
            shown = f"killed by signal {killed}" if killed is not None else f"exited {exit_code}"
            _tty_write(fd, f"\n[{label} {shown}] press enter to return\n")
            _await_enter(fd, pending_signal)
            if _tty_gone(fd):  # a hangup ended the wait: the same as SIGHUP
                interrupted = int(signal.SIGHUP)
        _output_on(fd)
        _restore(fd, snapshot, termios.TCSAFLUSH)
        _output_on(fd)
        return TerminalRun(exit_code, killed, interrupted, pgid)

    def _wait_terminal(
        self,
        proc: subprocess.Popen[bytes],
        pgid: int,
        fd: int,
        pending_signal: Callable[[], int | None],
    ) -> int | None:
        """Wait for the leader, continuing it when it stops. The signal that ended the wait, if
        any (the group is stopped before this returns)."""
        while True:
            try:
                pid, status = os.waitpid(proc.pid, os.WNOHANG | os.WUNTRACED)
            except ChildProcessError:  # reaped by someone else: the status is lost
                proc.returncode = _LOST_STATUS
                return None
            if pid != 0:
                if os.WIFSTOPPED(status):  # Ctrl-Z, or a read from the background: carry on
                    _hand_over(fd, pgid)
                    continue
                proc.returncode = os.waitstatus_to_exitcode(status)
                return None
            signum = pending_signal()
            if signum is None and _tty_gone(fd):  # a hangup that no signal told us about
                signum = int(signal.SIGHUP)
            if signum is not None:
                _signal_group(pgid, signum)
                _signal_group(pgid, signal.SIGCONT)  # a stopped group acts only once continued
                deadline = time.monotonic() + self.stop_grace
                while time.monotonic() < deadline and not _leader_exited(proc):
                    time.sleep(_POLL_SECONDS)
                _stop_group(proc, pgid, self.stop_grace, polite=False)
                _wait_group_gone(pgid)
                return signum
            time.sleep(_POLL_SECONDS)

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
        unaudited_locate: bool = False,
    ) -> LowerResult:
        """Call a sibling tool with ``args`` (never ticket text: that goes in ``stdin`` or files).

        A write (``is_write``) needs ``attempt``, begun and not finished; the caller finishes it.
        ``unaudited_locate`` lets exactly ``wtctl locate`` run without an attempt: it changes no
        ticket and no pull request (it may clone a repository when wtctl's own ``auto_clone`` is
        on), so a read-only check such as ``validate --probe`` may make it; any other command
        with the flag is a bug (``GatewayError``).
        With ``check`` a result whose exit is not in ``ok_exits`` raises its ``failure()``;
        without it every exit comes back for the caller's own mapping. A missing tool, a timeout,
        a spawn error and oversized output always raise ``LowerFailure``.
        """
        if tool not in TOOLS:
            raise GatewayError(f"unknown tool {tool!r}")
        if unaudited_locate and (tool, command_of(tool, args)) != ("wtctl", ("locate",)):
            raise GatewayError("unaudited_locate is only for wtctl locate")
        if is_write(tool, args) and not unaudited_locate and (attempt is None or attempt.finished):
            raise GatewayError(
                f"{tool} {' '.join(command_of(tool, args))} writes: begin an Attempt first"
            )
        child_env = self.env
        path = child_env.get("PATH") if child_env is not None else None
        found = _find_executable(self.tools[tool], path)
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
        except _CwdMissing as exc:
            raise LowerFailure(
                code="lower_failed",
                message=f"{tool} was not started: its working directory is not a directory",
                tool=tool,
                details={"cause": "cwd_missing"},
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
        temporary files, so there is no pipe to fill and no reader thread. The wait polls the sizes
        of the two output files, so a child that writes without bound is stopped at the cap, not
        after it exits. On timeout, the cap, or any exception while waiting (an interrupt
        included), exactly the child this call started is stopped."""
        if cwd is not None and not os.path.isdir(cwd):
            raise _CwdMissing
        with (
            tempfile.TemporaryFile() as out,
            tempfile.TemporaryFile() as err,
            tempfile.TemporaryFile() as inp,
        ):
            stdin_arg: int | IO[bytes] = subprocess.DEVNULL
            if stdin is not None:
                inp.write(stdin.encode("utf-8", errors="replace"))
                inp.flush()
                inp.seek(0)
                stdin_arg = inp
            # start_new_session puts the child out of reach of a signal sent to ticket-work; the
            # SIGTERM/SIGHUP handler of the start command (cli._stop_children_on_signal) unwinds
            # with SystemExit, so the handler below stops the group.
            proc = subprocess.Popen(
                list(argv),
                stdin=stdin_arg,
                stdout=out,
                stderr=err,
                cwd=cwd,
                env=dict(env) if env is not None else None,
                shell=False,
                close_fds=True,
                start_new_session=True,  # its own group: the pid is the group id
            )
            try:
                code = _wait_capped(proc, timeout, (out, err), list(argv))
            except BaseException:
                # SIGTERM to the group, then SIGKILL to it after the grace: no grandchild stays.
                _stop_group(proc, proc.pid, self.stop_grace, polite=True)
                raise
            return code, _read_capped(out), _read_capped(err)


def _wait_capped(
    proc: subprocess.Popen[bytes],
    timeout: float | None,
    outputs: Sequence[IO[bytes]],
    argv: list[str],
) -> int:
    """Wait for ``proc``, failing early when an output file is over the cap or time runs out."""
    deadline = None if timeout is None else time.monotonic() + timeout
    poll = _FIRST_POLL_SECONDS
    while not _leader_exited(proc):
        step = poll
        poll = min(poll * 2, _POLL_SECONDS)
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(argv, timeout or 0.0)
            step = min(step, remaining)
        time.sleep(step)
        if any(os.fstat(handle.fileno()).st_size > MAX_OUTPUT_BYTES for handle in outputs):
            raise _TooMuchOutput
    _reap(proc, 0)  # not Popen.wait: see _reap
    assert proc.returncode is not None
    return proc.returncode


def _reject_constant(name: str) -> Any:
    raise ValueError(f"not JSON: {name}")


def _parse_json(text: str) -> Any:
    if not text.strip():
        return None
    try:
        return json.loads(text, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        return None
