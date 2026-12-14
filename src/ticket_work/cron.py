"""``cron install`` and ``cron uninstall``: the managed crontab block (docs/interface.md, cron).

The crontab is a shared, persistent, user-global resource, so every step is conservative:

- The block is the lines from ``# ticket-work managed`` to ``# ticket-work managed end``. Nothing
  outside it is ever changed: the rest of the crontab is carried over character for character
  (comments, environment lines, the trailing newline).
- The crontab is read with ``crontab -l`` and written with ``crontab -`` (the new text on stdin),
  never through a shell and never through a file whose name we choose. Every value written into the
  block fits a closed character set (``SAFE``); nothing else is quoted or interpolated.
- A crontab that cannot be read, holds a NUL or a replacement character (the text was not valid
  UTF-8), or has a malformed or foreign-edited block is refused and left as it is.
- The read-modify-write runs under a ``flock`` on ``cron.lock`` in the state directory; the
  previous crontab text is kept in ``crontab.previous`` (mode 0600) before a write.
- ``--dry-run`` reads the crontab and writes nothing (no lock, no state file).

``cron.json`` in the state directory records whether the block starts tickets automatically, so
offline ``validate`` can warn about unattended runs without starting a process.

TODO(#40): the README, the install commands and the example configuration document these commands.
"""

from __future__ import annotations

import argparse
import fcntl
import grp
import json
import os
import pwd
import re
import shutil
import stat
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .gateway import TOOLS, Gateway, GatewayError, GatewayTimeout
from .readside import CommandError, Output
from .sanitize import sanitize_text
from .statedir import StateError, open_state_dir, state_dir_path

START_LINE = "# ticket-work managed"
END_LINE = "# ticket-work managed end"
ACTOR = "auto:cron"
DEFAULT_SYNC_INTERVAL = "10m"
DEFAULT_START_INTERVAL = "30m"
LOCK_FILE = "cron.lock"
PREVIOUS_FILE = "crontab.previous"
MARKER_FILE = "cron.json"
MAX_MARKER_BYTES = 4096
CRONTAB_TIMEOUT = 30.0
FIXED_PATH = ("/usr/local/bin", "/usr/bin", "/bin")

# Every value that reaches a crontab line (a path, a board name) matches this: no whitespace, no
# quote, no `%` (cron turns it into a newline), no shell metacharacter.
SAFE = r"[A-Za-z0-9_@+=:,./-]+"
_SAFE_RE = re.compile(SAFE)
_BOARD = r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}"
_SCHEDULE = r"(?:\*/[0-9]{1,2} \* \* \* \*|0 \*/[0-9]{1,2} \* \* \*|0 0 \* \* \*)"
_EXE = rf"{SAFE}(?: -m ticket_work)?"
_OWN_LINE = re.compile(
    rf"{_SCHEDULE} {_EXE} (?:sync --quiet --actor {ACTOR}"
    rf"|start --auto --quiet --actor {ACTOR}(?: --board {_BOARD})?)"
)
_ENV_LINE = re.compile(rf"(?:PATH|XDG_CONFIG_HOME|XDG_STATE_HOME)={SAFE}")
_NO_CRONTAB = "no crontab for"
REMINDER = (
    'reminder: schedule "ticket-queue refresh" in cron too '
    "(claim states are as fresh as its last refresh)"
)


def schedule(interval: str) -> str:
    """The cron time fields of one of ticket-queue's closed intervals (local time)."""
    number = int(interval[:-1])
    if interval.endswith("m"):
        return f"*/{number} * * * *"
    return "0 0 * * *" if number == 24 else f"0 */{number} * * *"


def _refuse(message: str, reason: str, **details: Any) -> CommandError:
    return CommandError(2, "invalid_argument", message, reason=reason, details=details)


def _lower(message: str, reason: str) -> CommandError:
    return CommandError(12, "lower_failed", message, reason=reason)


def _check_safe(value: str, what: str, *, absolute: bool = True) -> str:
    if not _SAFE_RE.fullmatch(value) or (absolute and not os.path.isabs(value)):
        raise _refuse(
            f"{what} holds a character that cannot be written to a crontab", "unsafe_value"
        )
    return value


def _private_group(gid: int) -> bool:
    """The group is the effective group, is named like the user and has no other member."""
    if gid != os.getegid():
        return False
    try:
        user = pwd.getpwuid(os.geteuid()).pw_name
        group = grp.getgrgid(gid)
    except KeyError:
        return False
    return group.gr_name == user and all(member == user for member in group.gr_mem)


def _trusted_directory(path: str, what: str) -> None:
    """The directory is absolute, safe to write (no ``:``, it is a PATH entry), owned by root or
    the user and not writable by others. A directory the group can write is accepted only when the
    user owns it and its group is the user's primary group (the private-group convention), because
    a program found through it runs unattended."""
    _check_safe(path, what)
    if ":" in path:
        raise _refuse(f"{what} ({path}) holds a colon, which splits a PATH", "unsafe_value")
    try:
        info = os.stat(path)
    except OSError as exc:
        raise _refuse(
            f"{what} ({path}) cannot be inspected", "unsafe_path", directory=path
        ) from exc
    if not stat.S_ISDIR(info.st_mode):
        raise _refuse(f"{what} ({path}) is not a directory", "unsafe_path", directory=path)
    private_group = info.st_uid == os.geteuid() and _private_group(info.st_gid)
    if (
        info.st_uid not in (0, os.geteuid())
        or info.st_mode & stat.S_IWOTH
        or (info.st_mode & stat.S_IWGRP and not private_group)
    ):
        raise _refuse(
            f"{what} ({path}) is not owned by root or the user, or others can write to it",
            "unsafe_path",
            directory=path,
        )


def executable_words(argv0: str, path: str) -> list[str]:
    """The program a cron line runs, as words: the absolute path of the ``ticket-work``
    executable (links are not resolved), or, for a run as ``python -m ticket_work``, the
    executable found on ``path``, or the interpreter and module."""
    if Path(argv0).name == "ticket-work":
        if os.sep in argv0:
            return [os.path.abspath(argv0)]
        found = shutil.which(argv0, path=path)
        if found:
            return [os.path.abspath(found)]
    found = shutil.which("ticket-work", path=path)
    if found:
        return [os.path.abspath(found)]
    return [sys.executable, "-m", "ticket_work"]


def path_directories(words: Sequence[str], gateway: Gateway, path: str, home: str) -> list[str]:
    """The ``PATH`` of the block: the directory of the executable, of every sibling tool found now,
    ``~/.local/bin`` when it exists and is safe, then the fixed system directories."""
    found: list[str] = []

    def add(directory: str) -> None:
        if directory not in found:
            found.append(directory)

    add(os.path.dirname(words[0]))
    for tool in TOOLS:
        location = shutil.which(gateway.tools.get(tool, tool), path=path)
        if location:
            add(os.path.dirname(os.path.abspath(location)))
    local = os.path.join(home, ".local", "bin")
    if os.path.isdir(local) and local not in found:
        try:
            _trusted_directory(local, "~/.local/bin")
            add(local)
        except CommandError:
            pass  # not needed; the directories of the tools above are each checked
    for directory in found:
        _trusted_directory(directory, "a directory of the PATH line")
    for directory in FIXED_PATH:
        add(directory)
    return found


@dataclass(frozen=True)
class Plan:
    sync_interval: str
    start_interval: str | None
    block: list[str]


def build_block(
    *,
    words: Sequence[str],
    directories: Sequence[str],
    environment: Mapping[str, str],
    sync_interval: str,
    start_interval: str | None,
    boards: Sequence[str],
) -> list[str]:
    """The lines of the block. ``start_interval`` is ``None`` without ``--with-start``; ``boards``
    are the names of the boards that have a ``queue_board`` (none: one entry without
    ``--board``)."""
    for index, word in enumerate(words):
        _check_safe(word, "the ticket-work executable", absolute=index == 0)
    program = " ".join(words)
    lines = [
        START_LINE,
        "PATH=" + ":".join(_check_safe(d, "a PATH directory") for d in directories),
    ]
    for name in ("XDG_CONFIG_HOME", "XDG_STATE_HOME"):
        value = environment.get(name, "")
        if value and os.path.isabs(value):  # the tool itself ignores any other value
            lines.append(f"{name}={_check_safe(value, name)}")
    common = f"--quiet --actor {ACTOR}"
    lines.append(f"{schedule(sync_interval)} {program} sync {common}")
    if start_interval is not None:
        for board in boards or [None]:
            suffix = ""
            if board is not None:
                if not re.fullmatch(_BOARD, board):
                    raise _refuse("a board name cannot be written to a crontab", "unsafe_value")
                suffix = f" --board {board}"
            lines.append(f"{schedule(start_interval)} {program} start --auto {common}{suffix}")
    lines.append(END_LINE)
    for line in lines:
        if "\n" in line or "\r" in line or "%" in line:
            raise _refuse("a value contains a line break or a percent sign", "unsafe_value")
    return lines


# --- the crontab text ---


def _same(line: str, text: str) -> bool:
    return line.rstrip(" \t\r") == text


def locate_block(lines: list[str]) -> tuple[int, int] | None:
    """The index of the first and of the last line of the block, ``None`` when there is none.
    More than one start or end line, an end before the start and an end-less block are refused
    (``CommandError``): they are not replaced and not removed."""
    starts = [i for i, line in enumerate(lines) if _same(line, START_LINE)]
    ends = [i for i, line in enumerate(lines) if _same(line, END_LINE)]
    if not starts and not ends:
        return None
    if len(starts) != 1 or len(ends) != 1 or ends[0] < starts[0]:
        raise _lower(
            "the crontab holds a malformed ticket-work block (a missing, repeated or "
            "misplaced marker line); fix it by hand",
            "crontab_unusable",
        )
    return starts[0], ends[0]


def _own_block(lines: list[str]) -> None:
    for line in lines[1:-1]:
        line = line.rstrip(" \t\r")
        if not (_ENV_LINE.fullmatch(line) or _OWN_LINE.fullmatch(line)):
            raise _lower(
                "the ticket-work block holds a line that ticket-work did not write; "
                "remove the block by hand",
                "unsafe_block",
            )


def merge(text: str, block: Sequence[str] | None) -> str:
    """``text`` with its block replaced by ``block`` (appended when there is none), or removed
    when ``block`` is ``None``. Every other line stays as it is."""
    lines = text.split("\n")  # a text ending in "\n" ends with an empty last element
    found = locate_block(lines)
    if found is not None:
        first, last = found
        _own_block(lines[first : last + 1])
        replacement = list(block) if block is not None else []
        return "\n".join(lines[:first] + replacement + lines[last + 1 :])
    if block is None:
        return text
    if text and not text.endswith("\n"):
        text += "\n"
    return text + "\n".join(block) + "\n"


# --- crontab(1) -----------------------------------------------------------------------------------


def read_crontab(gateway: Gateway, environment: Mapping[str, str]) -> str:
    """The crontab of the user. A user without one has the empty text; every other failure,
    and a text that is not valid UTF-8 or holds a NUL, is exit 12."""
    try:
        result = gateway.run(["crontab", "-l"], env=environment, timeout=CRONTAB_TIMEOUT)
    except (FileNotFoundError, GatewayTimeout, GatewayError) as exc:
        raise _lower("crontab cannot be run to read the crontab", "crontab_failed") from exc
    if result.exit_code == 1 and _NO_CRONTAB in result.stderr:
        return ""
    if result.exit_code != 0:
        raise _lower(f"crontab -l failed (exit {result.exit_code})", "crontab_failed")
    if "\x00" in result.stdout or "�" in result.stdout:
        raise _lower("the crontab is not valid UTF-8 text", "crontab_unusable")
    return result.stdout


def write_crontab(gateway: Gateway, environment: Mapping[str, str], text: str) -> None:
    try:
        result = gateway.run(["crontab", "-"], stdin=text, env=environment, timeout=CRONTAB_TIMEOUT)
    except (FileNotFoundError, GatewayTimeout, GatewayError) as exc:
        raise _lower("crontab cannot be run to write the crontab", "crontab_failed") from exc
    if result.exit_code != 0:
        raise _lower(f"crontab - failed (exit {result.exit_code})", "crontab_failed")


# --- state files ---


def _write_private(directory_fd: int, name: str, text: str) -> None:
    """Replace ``name`` in the directory atomically with ``text`` (mode 0600)."""
    temporary = f".{name}.{os.getpid()}.tmp"
    fd = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
        dir_fd=directory_fd,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
    except BaseException:
        try:
            os.unlink(temporary, dir_fd=directory_fd)
        except OSError:
            pass
        raise


def start_installed(state_dir: Path) -> bool:
    """Whether ``cron install --with-start`` was the last install recorded (``False`` when the
    marker is absent or unreadable; nothing is created)."""
    try:
        fd = os.open(
            state_dir / MARKER_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        )
    except OSError:
        return False
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_MARKER_BYTES:
            return False
        with os.fdopen(fd, "rb", closefd=False) as handle:
            data = json.loads(handle.read(MAX_MARKER_BYTES + 1))
    except (OSError, ValueError):
        return False
    finally:
        os.close(fd)
    return isinstance(data, dict) and data.get("with_start") is True


# --- the commands ---


def _environment(path: str, home: str) -> dict[str, str]:
    """The environment of crontab(1): a locale that makes its messages stable, and nothing else
    the process holds."""
    return {"PATH": path, "HOME": home, "LC_ALL": "C"}


def cron_command(args: argparse.Namespace) -> Output:
    """``cron install`` and ``cron uninstall``; a refusal raises ``CommandError``."""
    context = args.context
    config = context.config
    assert config is not None
    gateway: Gateway = context.gateway or Gateway.from_config(config.data)
    path = os.environ.get("PATH", os.defpath)
    home = str(Path.home())
    environment = _environment(path, home)
    installing = args.action == "install"
    block: list[str] | None = None
    plan: Plan | None = None
    if installing:
        sync_interval = args.sync_interval or DEFAULT_SYNC_INTERVAL
        start_interval = (
            (args.start_interval or DEFAULT_START_INTERVAL) if args.with_start else None
        )
        boards = sorted(
            name for name, board in config.data["boards"].items() if board.get("queue_board")
        )
        words = executable_words(sys.argv[0], path)
        block = build_block(
            words=words,
            directories=path_directories(words, gateway, path, home),
            environment=os.environ,
            sync_interval=sync_interval,
            start_interval=start_interval,
            boards=boards,
        )
        plan = Plan(sync_interval, start_interval, block)

    if args.dry_run:
        before = read_crontab(gateway, environment)
        after = merge(before, block)
        return _output(args, plan, changed=after != before, text=after)

    try:
        directory = open_state_dir(state_dir_path())
    except StateError as exc:
        raise CommandError(12, "lower_failed", str(exc), reason=exc.reason) from exc
    try:
        lock = os.open(
            LOCK_FILE,
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=directory,
        )
    except OSError as exc:
        os.close(directory)
        raise CommandError(12, "lower_failed", "cannot open cron.lock", reason="state_io") from exc
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise CommandError(
                20, "refused", "another cron install or uninstall is running", reason="busy"
            ) from exc
        before = read_crontab(gateway, environment)
        after = merge(before, block)
        changed = after != before
        if changed:
            try:
                _write_private(directory, PREVIOUS_FILE, before)
            except OSError as exc:
                raise CommandError(
                    12, "lower_failed", "cannot keep the previous crontab", reason="state_io"
                ) from exc
            write_crontab(gateway, environment, after)
        _record_marker(directory, plan)
        return _output(args, plan, changed=changed, text=after)
    finally:
        os.close(lock)  # releases the flock
        os.close(directory)


def _record_marker(directory: int, plan: Plan | None) -> None:
    """Best effort: the marker only feeds an advisory notice of ``validate``."""
    try:
        if plan is not None:
            text = json.dumps({"with_start": plan.start_interval is not None}) + "\n"
            _write_private(directory, MARKER_FILE, text)
        else:
            os.unlink(MARKER_FILE, dir_fd=directory)
    except OSError:
        pass


def _output(args: argparse.Namespace, plan: Plan | None, *, changed: bool, text: str) -> Output:
    dry = bool(args.dry_run)
    if plan is not None:
        data: dict[str, Any] = {
            "installed": True,
            "changed": changed,
            "sync_interval": plan.sync_interval,
            "start_interval": plan.start_interval,
            "block": plan.block,
            "dry_run": dry,
        }
    else:
        data = {"installed": False, "changed": changed, "dry_run": dry}
    state = "changed" if changed else "unchanged"
    lines = [
        f"ticket-work cron {args.action}: {state}" + (" (dry run, nothing written)" if dry else "")
    ]
    if dry:
        shown = text.split("\n")
        if shown[-1] == "":
            shown.pop()
        lines.append("resulting crontab:" if shown else "resulting crontab: (empty)")
        lines.extend(sanitize_text(line) for line in shown)
    if plan is not None and not args.quiet:
        lines.append(REMINDER)
    return Output(data=data, stdout=lines)
