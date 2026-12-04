"""The state directory (docs/interface.md, Files): its path and a checked open.

``~/.local/state/ticket-work`` under the password-database home, or ``$XDG_STATE_HOME/ticket-work``
when that variable is an absolute path. The directory is created with mode 0700 and refused when it
is a symbolic link, belongs to another user or is writable by group or others.
"""

from __future__ import annotations

import os
import pwd
import stat
from collections.abc import Mapping
from pathlib import Path

TOOL = "ticket-work"


class StateError(Exception):
    """A state, audit or log failure. ``reason`` is a snake_case word; the message never carries
    a record value."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def state_dir_path(env: Mapping[str, str] | None = None) -> Path:
    """The state directory of this tool (not created)."""
    env = os.environ if env is None else env
    base = env.get("XDG_STATE_HOME", "")
    if base and os.path.isabs(base):
        return Path(base) / TOOL
    return Path(pwd.getpwuid(os.geteuid()).pw_dir) / ".local" / "state" / TOOL


def _unsafe(why: str) -> StateError:
    return StateError("unsafe_state_dir", f"the state directory is not safe: {why}")


def _make_parents(path: Path) -> None:
    """Create the missing ancestors of the state directory with mode 0700 (``Path.mkdir`` would
    create them with the default mode). An existing ancestor is left as it is."""
    missing: list[Path] = []
    while not path.exists():
        missing.append(path)
        if path.parent == path:
            break
        path = path.parent
    for directory in reversed(missing):
        try:
            os.mkdir(directory, 0o700)
        except FileExistsError:
            pass


def open_state_dir(path: Path, *, create: bool = True) -> int:
    """Open ``path`` as a directory descriptor after the safety checks; the caller closes it."""
    if create:
        try:
            _make_parents(path.parent)
            os.mkdir(path, 0o700)
        except FileExistsError:
            pass
        except OSError as exc:
            raise StateError("state_io", "cannot create the state directory") from exc
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        raise _unsafe("it cannot be opened (missing, not a directory or a symbolic link)") from exc
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid():
            raise _unsafe("it belongs to another user")
        if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise _unsafe("it is writable by group or others")
    except OSError as exc:
        os.close(fd)
        raise StateError("state_io", "cannot inspect the state directory") from exc
    except BaseException:
        os.close(fd)
        raise
    return fd
