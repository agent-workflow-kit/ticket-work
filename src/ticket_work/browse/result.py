"""The ``--result-file`` of ``browse`` (docs/interface.md, browse; schemas/cli/browse-result.json).

Written only on exit 0 and only when the flag was given: a temporary file in the same directory
(mode 0600, never following a link), synced, then renamed over the target. An existing file is
replaced; a symbolic link at the target is refused, never followed.
"""

from __future__ import annotations

import json
import os
import secrets
import stat

INTENTS = ("back", "open")
MAX_PATH = 4096
NAME_MAX = 255
TEMPORARY_OVERHEAD = (
    40  # ".", ".", PID, ".", 8 hex digits, ".tmp": room kept for the temporary name
)


class ResultFileError(Exception):
    """The result file cannot be used or written (the message holds no file content)."""


def path_problem(path: str) -> str | None:
    """Why ``path`` cannot be a result file, or None. Creates and writes nothing."""
    if not path or len(path) > MAX_PATH:
        return "the path is empty or longer than 4096 characters"
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in path):
        return "the path holds a control character"
    try:
        encoded = os.fsencode(path)
    except UnicodeEncodeError:
        return "the path cannot be encoded for the file system"
    if any(len(part) > NAME_MAX for part in encoded.split(b"/")):
        return "a component of the path is longer than 255 bytes"
    if len(os.path.basename(encoded)) > NAME_MAX - TEMPORARY_OVERHEAD:
        return "the file name is too long (at most 215 bytes: the temporary name is longer)"
    directory = os.path.dirname(path) or "."
    try:
        parent = os.stat(directory)
    except OSError:
        return "the directory does not exist"
    if not stat.S_ISDIR(parent.st_mode):
        return "the parent is not a directory"
    if not os.access(directory, os.W_OK | os.X_OK):
        return "the directory is not writable"
    try:
        target = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError:
        return "the path cannot be inspected"
    if stat.S_ISLNK(target.st_mode):
        return "the path is a symbolic link"
    if not stat.S_ISREG(target.st_mode):
        return "the path exists and is not a regular file"
    return None


def write(path: str, intent: str, selected: list[str]) -> None:
    """Write the result atomically; ``ResultFileError`` when that fails (nothing is left over)."""
    if intent not in INTENTS:
        raise ValueError(f"unknown intent {intent!r}")
    problem = path_problem(path)
    if problem is not None:
        raise ResultFileError(problem)
    directory = os.path.dirname(path) or "."
    temporary = os.path.join(
        directory, f".{os.path.basename(path)}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    )
    payload = json.dumps({"intent": intent, "selected": selected}, indent=1) + "\n"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    try:
        fd = os.open(temporary, flags, 0o600)
    except OSError as exc:
        raise ResultFileError("the temporary file cannot be created") from exc
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)  # whatever the umask said
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except OSError as exc:
        _remove(temporary)
        raise ResultFileError("the result cannot be written") from exc
    _sync_directory(directory)


def _remove(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def _sync_directory(directory: str) -> None:
    """Make the rename durable; a failure here does not undo it."""
    try:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)
