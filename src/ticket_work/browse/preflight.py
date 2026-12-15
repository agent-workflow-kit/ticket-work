"""The preflight of ``browse``: every refusal, in the documented order, before the screen changes
and before any file is created (docs/interface.md, browse; docs/design/browse-tui.md, Preflight
order). The store is opened last, as ``list`` opens it, and closed again: the screen reads it
itself in a later stage.

Textual is imported here only to find out whether the extra is installed.
"""

from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass
from typing import Any

from .. import query, readside
from ..context import Context, ContextError, build_context
from ..sanitize import sanitize_text
from . import refresh, result

TTY_PATH = "/dev/tty"
INSTALL_COMMAND = (
    "uv tool install 'ticket-work[tui] @ git+https://github.com/agent-workflow-kit/ticket-work'"
)
MAX_FOCUS = 256


class PreflightError(Exception):
    """A refusal of ``browse``: exit 2, code ``invalid_argument``, with a ``reason``."""

    def __init__(self, message: str, reason: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.reason = reason
        self.details = details or {}


@dataclass(frozen=True)
class Plan:
    """What the screen needs, all of it checked."""

    context: Context
    actor: str
    config_path: str | None
    decision_ids: list[str]
    verbose: bool
    quiet: bool
    focus: str | None
    query: query.Query | None
    query_text: str | None
    warning: str | None
    result_file: str | None
    refresh_seconds: float | None = None  # browse.refresh_interval; None: no periodic read


@dataclass(frozen=True)
class ResolvedQuery:
    query: query.Query | None
    text: str | None
    warning: str | None


# 1. The extra


def require_extra() -> None:
    """``tui_missing`` unless Textual can be imported (a broken install counts as missing)."""
    try:
        import textual  # noqa: F401
    except Exception as exc:  # ImportError, or a half-installed package failing on import
        raise PreflightError(
            "browse needs the optional extra: install it with "
            f"`{INSTALL_COMMAND}`; `ticket-work list` and `ticket-work show KEY` work without it",
            "tui_missing",
        ) from exc


# 2. The terminal


def terminal_problem() -> str | None:
    """Why there is no usable terminal, or None: stdin and stdout are terminals, ``/dev/tty``
    opens, and ``TERM`` is neither unset nor ``dumb`` (a full-screen interface needs cursor
    addressing)."""
    for name, stream in (("stdin", sys.stdin), ("stdout", sys.stdout)):
        try:
            if not stream.isatty():
                return f"{name} is not a terminal"
        except (AttributeError, ValueError, OSError):
            return f"{name} is not a terminal"
    try:
        os.close(os.open(TTY_PATH, os.O_RDWR | os.O_NOCTTY))
    except OSError:
        return f"{TTY_PATH} cannot be opened"
    term = os.environ.get("TERM")
    if not term or term == "dumb":
        return "TERM is unset or dumb"
    return None


def require_terminal() -> None:
    problem = terminal_problem()
    if problem is not None:
        raise PreflightError(
            f"browse needs a terminal ({problem}); use `ticket-work list` or "
            "`ticket-work show KEY` instead",
            "no_terminal",
        )


# 3. The flags


def check_flags(args: argparse.Namespace) -> None:
    for flag in ("yes", "dry_run", "json"):
        if getattr(args, flag):
            name = "--" + flag.replace("_", "-")
            raise PreflightError(
                f"browse takes no {name}: the screen has no JSON form and never skips a dialog",
                "invalid_combination",
            )
    for flag in ("focus", "query", "result_file"):
        if len(getattr(args, flag) or []) > 1:
            name = "--" + flag.replace("_", "-")
            raise PreflightError(f"give {name} once", "invalid_combination")


# 6. --focus


def check_focus(text: str) -> str:
    """``--focus`` is a ticket key or ``site:KEY`` (the grammar of ``show``); a work item is
    looked up later, so a key with no item is a notice on the screen, not an error."""
    bad = (
        len(text) > MAX_FOCUS
        or not text.isascii()
        or not text.isprintable()
        or text != text.strip()
    )
    if not bad:
        try:
            readside.parse_typed_key(text)
        except readside.CommandError:
            bad = True
    if bad:
        raise PreflightError(
            "--focus is not a ticket key (for example PROJ-123 or site:PROJ-123)", "bad_focus"
        )
    return text


# 7. The query


def resolve_query(flag: str | None, configured: str | None) -> ResolvedQuery:
    """``--query`` wins over ``browse.query``. A bad ``--query`` is refused with the reason and
    position ``list`` gives; a bad ``browse.query`` is a warning and is ignored (it never fails a
    command)."""
    if flag is not None:
        try:
            return ResolvedQuery(query.parse(flag), flag, None)
        except query.QueryError as exc:
            details = {} if exc.position is None else {"position": exc.position}
            raise PreflightError(str(exc), exc.reason, details) from exc
    if configured is None:
        return ResolvedQuery(None, None, None)
    try:
        return ResolvedQuery(query.parse(configured), configured, None)
    except query.QueryError as exc:
        warning = sanitize_text(f"browse.query ignored: {exc}")
        return ResolvedQuery(None, None, warning)


# 8. The result file


def check_result_path(path: str) -> None:
    problem = result.path_problem(path)
    if problem is not None:
        raise PreflightError(f"--result-file cannot be used: {problem}", "result_file")


def prepare(args: argparse.Namespace) -> Plan:
    """Run the preflight in order; raises ``PreflightError`` (exit 2), or the store's own
    ``StateError`` (exit 12 or 1, as for ``list``)."""
    require_extra()
    require_terminal()
    check_flags(args)
    try:
        context = build_context(args)  # the configuration, then the actor (human_only)
    except ContextError as exc:
        raise PreflightError(str(exc), exc.reason, exc.details) from exc
    assert context.config is not None
    focus = check_focus(args.focus[0]) if args.focus else None
    resolved = resolve_query(
        args.query[0] if args.query else None, context.config.data["browse"]["query"]
    )
    result_file = args.result_file[0] if args.result_file else None
    if result_file is not None:
        check_result_path(result_file)
    store = context.open_store_if_exists()  # the store, last
    if store is not None:
        store.close()
    return Plan(
        context=context,
        actor=context.actor,
        config_path=args.config,
        decision_ids=list(args.decision_id or []),
        verbose=args.verbose,
        quiet=args.quiet,
        focus=focus,
        query=resolved.query,
        query_text=resolved.text,
        warning=resolved.warning,
        result_file=result_file,
        refresh_seconds=refresh.interval_seconds(context.config.data["browse"]["refresh_interval"]),
    )
