"""``audit.jsonl`` and ``log.jsonl``: sanitized, validated, flock-guarded appends.

Rules: docs/interface.md "Audit and log"; shapes: schemas/audit.json and schemas/log.json.

``append_audit(state_dir, record, *, now=None)``
    Append one audit record and return it as written. ``record`` holds every schema field except
    ``v``, ``seq`` and ``ts``. Raises ``StateError``: for an ``attempted`` record the caller then
    refuses to send the write, for an outcome record it only warns.

``Attempt``
    The pair of one external action: ``Attempt.begin(...)`` writes the ``attempted`` record,
    ``finish(...)`` the outcome with the same ``attempt_id``.

``append_log(state_dir, record, *, warn=..., now=None)``
    Best effort: on any failure it warns once and returns the warning, it never raises.
"""

from __future__ import annotations

import fcntl
import json
import os
import secrets
import stat
import sys
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from jsonschema.exceptions import best_match

from . import schemafiles
from .sanitize import cap_text, sanitize_line
from .statedir import StateError, open_state_dir

AUDIT_FILE = "audit.jsonl"
LOG_FILE = "log.jsonl"
MAX_RECORD_BYTES = 64 * 1024
LOCK_TIMEOUT = 10.0
MAX_SEQ = 2**53
_TAIL_BYTES = 64 * 1024
_SCAN_LINE = 1024 * 1024
_B32 = "abcdefghijklmnopqrstuvwxyz234567"
_HEADER = ("v", "seq", "ts")

__all__ = [
    "AUDIT_FILE",
    "LOG_FILE",
    "Attempt",
    "StateError",
    "append_audit",
    "append_log",
    "new_attempt_id",
]


def new_attempt_id() -> str:
    """A fresh ``attempt_id`` (matches ``defs.json#/$defs/attempt_id``)."""
    return "at-" + "".join(secrets.choice(_B32) for _ in range(16))


def _timestamp(now: datetime | None) -> str:
    return (now or datetime.now(UTC)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- cleaning and validation -------------------------------------------------------------------


def _line(text: str) -> str:
    # Sanitizing never shortens text by more than half (CRLF to one character), so a string of
    # more than twice the record limit cannot fit a record: refuse it without processing it.
    if len(text) > 2 * MAX_RECORD_BYTES:
        raise StateError("record_too_large", "the record is too large")
    return sanitize_line(text)


def _clean(node: object) -> object:
    """Sanitize every string (and key) of a JSON-like tree as a line."""
    if isinstance(node, str):
        return _line(node)
    if isinstance(node, Mapping):
        return {(_line(k) if isinstance(k, str) else k): _clean(v) for k, v in node.items()}
    if isinstance(node, list | tuple):
        return [_clean(v) for v in node]
    return node


def _where(error: Any) -> str:
    parts = [
        p if isinstance(p, int) else cap_text(sanitize_line(str(p)), 64)[0]
        for p in error.absolute_path
    ]
    return ".".join(str(p) for p in parts)


def _describe(error: Any) -> str:
    where = _where(error)
    if where:
        return f"record field {where} is invalid"
    if error.validator == "additionalProperties":
        return "record has an unknown field"
    return "record is invalid"


def _prepare(schema_name: str, record: Mapping[str, object]) -> dict[str, object]:
    """The cleaned record, validated with placeholder header fields. The message of a failure
    names the field, never its value."""
    if not isinstance(record, Mapping):
        raise StateError("record_invalid", "the record must be a mapping")
    if any(k in record for k in _HEADER):
        raise StateError("record_invalid", "the caller must not set v, seq or ts")
    try:
        cleaned = _clean(record)
        assert isinstance(cleaned, dict)
        probe = {"v": 1, "seq": 1, "ts": "1970-01-01T00:00:00Z", **cleaned}
        error = best_match(schemafiles.validator(schema_name).iter_errors(probe))
    except (RecursionError, TypeError, AssertionError) as exc:
        raise StateError("record_invalid", "the record cannot be validated") from exc
    if error is not None:
        raise StateError("record_invalid", _describe(error))
    if schema_name == "audit.json":
        # `changed` is null while the outcome is not known (attempted, unknown), else a boolean.
        if (cleaned["result"] in ("attempted", "unknown")) != (cleaned["changed"] is None):
            raise StateError("record_invalid", "record field changed is invalid")
    return cleaned


def _key_order(schema_name: str, record: Mapping[str, object]) -> list[str]:
    schema = schemafiles.load_schema(schema_name)
    if "oneOf" in schema:
        for branch in schema["oneOf"]:
            if branch["properties"]["event"]["const"] == record.get("event"):
                return list(branch["properties"])
    return list(schema["properties"])


def _encode(schema_name: str, header: dict[str, object], cleaned: dict[str, object]) -> bytes:
    merged = {**header, **cleaned}
    ordered = {k: merged[k] for k in _key_order(schema_name, merged) if k in merged}
    try:
        text = json.dumps(ordered, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    except (ValueError, TypeError, RecursionError) as exc:
        raise StateError("record_invalid", "the record cannot be encoded as JSON") from exc
    line = text.encode("ascii") + b"\n"
    if len(line) > MAX_RECORD_BYTES:
        raise StateError("record_too_large", "the record is too large")
    return line


# --- the file ----------------------------------------------------------------------------------


def _lock(fd: int, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise StateError("lock_timeout", "the file is locked by another process") from None
            time.sleep(0.01)
        except OSError as exc:
            raise StateError("state_io", "cannot lock the file") from exc


def _close(fd: int) -> None:
    """Cleanup close: data is already written and synced, so a failure must not mask anything."""
    try:
        os.close(fd)
    except OSError:
        pass


def _open_file(dir_fd: int, name: str) -> tuple[int, bool]:
    """Open (creating) the file; the flag tells whether this call created it."""
    flags = os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC
    created = True
    try:
        try:
            fd = os.open(name, flags | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dir_fd)
        except FileExistsError:
            created = False
            fd = os.open(name, flags, dir_fd=dir_fd)
    except OSError as exc:
        raise StateError("state_io", f"cannot open {name}") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise StateError("unsafe_state_dir", f"{name} is not a regular file of this user")
        if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise StateError("unsafe_state_dir", f"{name} is writable by group or others")
    except OSError as exc:
        os.close(fd)
        raise StateError("state_io", f"cannot inspect {name}") from exc
    except BaseException:
        os.close(fd)
        raise
    return fd, created


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    try:
        while view:
            view = view[os.write(fd, view) :]
    except OSError as exc:
        raise StateError("state_io", "cannot write the record") from exc


def _seq_of(line: bytes) -> int | None:
    try:
        doc = json.loads(line)
    except (ValueError, RecursionError):
        return None
    seq = doc.get("seq") if isinstance(doc, dict) else None
    ok = isinstance(seq, int) and not isinstance(seq, bool) and 1 <= seq <= MAX_SEQ
    return seq if ok else None


def _scan_max_seq(fd: int) -> int:
    best = 0
    try:
        with os.fdopen(os.dup(fd), "rb") as fh:
            fh.seek(0)
            while piece := fh.readline(_SCAN_LINE):
                if not piece.endswith(b"\n") and len(piece) == _SCAN_LINE:
                    while (rest := fh.readline(_SCAN_LINE)) and not rest.endswith(b"\n"):
                        pass
                    continue
                seq = _seq_of(piece)
                if seq is not None:
                    best = max(best, seq)
    except OSError as exc:
        raise StateError("state_io", "cannot scan the file") from exc
    return best


def _next_seq(fd: int, size: int) -> tuple[int, bytes]:
    """The next ``seq`` and the repair prefix (a newline when the tail is torn)."""
    if size == 0:
        return 1, b""
    start = max(0, size - _TAIL_BYTES)
    try:
        tail = os.pread(fd, size - start, start)
    except OSError as exc:
        raise StateError("state_io", "cannot read the file tail") from exc
    prefix = b"" if tail.endswith(b"\n") else b"\n"
    body = tail[:-1] if tail.endswith(b"\n") else tail
    cut = body.rfind(b"\n")
    last = None if cut == -1 and start > 0 else body[cut + 1 :]
    seq = _seq_of(last) if last is not None else None
    if seq is None or prefix:
        # A torn tail is not a record: the highest seq of the whole file is the safe answer.
        seq = _scan_max_seq(fd)
    if seq >= MAX_SEQ:
        raise StateError("state_io", "the sequence is exhausted")
    return seq + 1, prefix


def _append(
    schema_name: str,
    file_name: str,
    state_dir: Path,
    record: Mapping[str, object],
    *,
    now: datetime | None,
    sync: bool,
    lock_timeout: float = LOCK_TIMEOUT,
) -> dict[str, object]:
    cleaned = _prepare(schema_name, record)
    dir_fd = open_state_dir(state_dir)
    try:
        fd, created = _open_file(dir_fd, file_name)
        try:
            _lock(fd, lock_timeout)
            try:
                size = os.fstat(fd).st_size
            except OSError as exc:
                raise StateError("state_io", f"cannot inspect {file_name}") from exc
            seq, prefix = _next_seq(fd, size)
            header: dict[str, object] = {"v": 1, "seq": seq, "ts": _timestamp(now)}
            line = _encode(schema_name, header, cleaned)
            _write_all(fd, prefix + line)
            if sync:
                try:
                    os.fsync(fd)
                except OSError as exc:
                    raise StateError("state_io", f"cannot sync {file_name}") from exc
            if created:
                # The new directory entry must survive a crash too, whatever the record type.
                try:
                    os.fsync(dir_fd)
                except OSError as exc:
                    if sync:
                        raise StateError("state_io", f"cannot sync {file_name}") from exc
            return json.loads(line)
        finally:
            _close(fd)  # also releases the flock
    finally:
        _close(dir_fd)


# --- audit -------------------------------------------------------------------------------------


def append_audit(
    state_dir: Path,
    record: Mapping[str, object],
    *,
    now: datetime | None = None,
    lock_timeout: float = LOCK_TIMEOUT,
) -> dict[str, object]:
    """Append one audit record; an ``attempted`` record is flushed to disk first."""
    return _append(
        "audit.json",
        AUDIT_FILE,
        state_dir,
        record,
        now=now,
        sync=isinstance(record, Mapping) and record.get("result") == "attempted",
        lock_timeout=lock_timeout,
    )


class Attempt:
    """One external action: the ``attempted`` record, then exactly one outcome record."""

    def __init__(
        self,
        state_dir: Path,
        *,
        attempt_id: str,
        actor: str,
        decision_id: list[str],
        target: str,
        action: str,
        inputs: Mapping[str, object],
    ) -> None:
        self._state_dir = state_dir
        self._base: dict[str, object] = {
            "attempt_id": attempt_id,
            "actor": actor,
            "decision_id": list(decision_id),
            "target": target,
            "action": action,
            "inputs": dict(inputs),
        }
        self.attempt_id = attempt_id
        self.finished = False

    @classmethod
    def begin(
        cls,
        state_dir: Path,
        *,
        actor: str,
        decision_id: list[str],
        target: str,
        action: str,
        inputs: Mapping[str, object],
        attempt_id: str | None = None,
        now: datetime | None = None,
    ) -> Attempt:
        """Write the ``attempted`` record; raises ``StateError`` (the write must then not be
        sent)."""
        attempt = cls(
            state_dir,
            attempt_id=attempt_id or new_attempt_id(),
            actor=actor,
            decision_id=decision_id,
            target=target,
            action=action,
            inputs=inputs,
        )
        append_audit(state_dir, {**attempt._base, "result": "attempted", "changed": None}, now=now)
        return attempt

    def finish(
        self,
        result: str,
        *,
        changed: bool | None,
        reason: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, object]:
        """Write the outcome record. ``changed`` is a bool for ok, failed and partial and
        ``None`` for unknown (the request may have been sent with no answer)."""
        if self.finished:
            raise StateError("record_invalid", "the attempt already has an outcome")
        if result == "attempted":
            raise StateError("record_invalid", "an outcome cannot be 'attempted'")
        if (result == "unknown") != (changed is None):
            raise StateError("record_invalid", "changed is null exactly for an unknown result")
        record: dict[str, object] = {**self._base, "result": result, "changed": changed}
        if reason is not None:
            record["reason"] = reason
        written = append_audit(self._state_dir, record, now=now)
        self.finished = True
        return written


# --- log ---------------------------------------------------------------------------------------


def _stderr_warning(message: str) -> None:
    try:
        sys.stderr.write(message + "\n")
    except (OSError, ValueError):
        pass


def append_log(
    state_dir: Path,
    record: Mapping[str, object],
    *,
    warn: Callable[[str], None] = _stderr_warning,
    now: datetime | None = None,
    lock_timeout: float = LOCK_TIMEOUT,
) -> str | None:
    """Append one log record; on any failure warn once, return the warning, never raise."""
    try:
        _append(
            "log.json",
            LOG_FILE,
            state_dir,
            record,
            now=now,
            sync=False,
            lock_timeout=lock_timeout,
        )
    except StateError as exc:
        reason = exc.reason
    except Exception as exc:  # the sink never fails the command, whatever went wrong
        reason = type(exc).__name__
    else:
        return None
    message = sanitize_line(f"warning: the log was not written ({reason})")
    try:
        warn(message)
    except Exception:  # a failing callback never fails the command either
        pass
    return message
