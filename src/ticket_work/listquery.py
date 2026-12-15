"""``list --query`` and ``--query-file``: the query text of one invocation, read and parsed
(docs/interface.md, list and show). The engine is ``query.py``; this module reads the text source
(the argument, a regular file or standard input) and maps ``QueryError`` to the command error.
"""

from __future__ import annotations

import argparse
import os
import stat
import sys
from collections.abc import Callable

from . import query

MAX_FILE_BYTES = 4096  # a query file (or standard input) holds at most 4 KiB


def _file_error(message: str) -> query.QueryError:
    return query.QueryError("query_file", message)


def _read_stdin() -> bytes:
    buffer = getattr(sys.stdin, "buffer", None)  # None: standard input is closed
    if buffer is None:
        raise OSError("standard input is not available")
    data = buffer.read(MAX_FILE_BYTES + 1)
    return data if isinstance(data, bytes) else b""


def read_query_file(path: str, stdin: Callable[[], bytes] | None = None) -> str:
    """The query text of a file, or of standard input for ``-``: a regular file (never through a
    symbolic link) of at most 4 KiB of strict UTF-8, with at most one trailing newline removed.
    Nothing else is trimmed, so every position the parser reports counts characters of the text it
    was given. Anything unreadable is a ``QueryError`` with reason ``query_file``; the text is
    never echoed."""
    try:
        if path == "-":
            raw = (stdin or _read_stdin)()
        else:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as handle:
                if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                    raise _file_error("the query file is not a regular file")
                raw = handle.read(MAX_FILE_BYTES + 1)
    except (OSError, ValueError) as exc:  # ValueError: a closed standard input
        raise _file_error("the query file cannot be read") from exc
    if len(raw) > MAX_FILE_BYTES:
        raise _file_error("the query file is longer than 4 KiB")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _file_error("the query file is not UTF-8 text") from exc
    for newline in ("\r\n", "\n"):
        if text.endswith(newline):
            return text[: -len(newline)]
    return text


def stdin_sources(args: argparse.Namespace) -> int:
    """How many of the query sources of ``args`` read standard input."""
    return sum(1 for path in args.query_file or [] if path == "-")


def check_sources(args: argparse.Namespace) -> tuple[str, str] | None:
    """The refusal (message, reason) for a bad mix of ``--query`` and ``--query-file``, or None:
    one source at most; two ``-`` sources are ``stdin_conflict``, any other pair
    ``invalid_combination``."""
    if stdin_sources(args) > 1:
        return ("standard input can be read once; give one --query-file -", "stdin_conflict")
    if len(args.query or []) + len(args.query_file or []) > 1:
        return ("give one of --query and --query-file, once", "invalid_combination")
    return None


def resolve(args: argparse.Namespace) -> query.Query | None:
    """The parsed query of the invocation, or None when it has none. A refused query or source
    is a ``QueryError`` (the caller makes it exit 2)."""
    refusal = check_sources(args)
    if refusal is not None:
        raise query.QueryError(refusal[1], refusal[0])
    text: str | None = None
    if args.query:
        text = args.query[0]
    elif args.query_file:
        text = read_query_file(args.query_file[0])
    if text is None:
        return None
    return query.parse(text)
