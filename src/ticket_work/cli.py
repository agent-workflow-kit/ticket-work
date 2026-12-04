"""Command-line entry point for ticket-work.

This module owns the argument grammar (docs/interface.md, Commands and Global flags), the exit
code mapping and the error envelope. Every command is registered here; a command whose issue has
not landed yet exits 1 with the reason ``not_implemented``.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Callable
from typing import Any, NoReturn

from . import __version__

PROG = "ticket-work"
DESCRIPTION = (
    "Own the lifecycle of a worked ticket: claim, transition, launch an implement "
    "agent, link the PR, and follow it to done."
)

EXIT_OK = 0
EXIT_INTERNAL = 1
EXIT_USAGE = 2

ACTOR_RE = re.compile(r"^(human|auto):[A-Za-z0-9._@-]{1,64}$")
DECISION_ID_RE = re.compile(r"^[A-Za-z0-9._:@/-]{1,128}$")
# Closed set of hook names (schemas/hooks/).
HOOK_NAMES = (
    "pre-enqueue",
    "pre-transition",
    "pre-launch",
    "post-start-failed",
    "post-status",
    "post-link",
    "post-pending",
    "post-attention",
)
# Commands that accept --hook (docs/interface.md, Global flags).
HOOK_COMMANDS = frozenset({"start", "resume", "confirm", "stop", "sync", "link", "unlink"})
# ticket-queue's closed interval set, accepted by cron install.
INTERVALS = "1m 2m 3m 4m 5m 6m 10m 12m 15m 20m 30m 1h 2h 3h 4h 6h 8h 12h 24h".split()
MODES = ("interactive", "headless")
# Public commands in help order; `_job` is internal.
PUBLIC_COMMANDS = (
    "start",
    "resume",
    "sync",
    "list",
    "show",
    "stop",
    "link",
    "unlink",
    "pending",
    "confirm",
    "reject",
    "cron",
    "export",
    "prune",
    "validate",
)
INTERNAL_COMMANDS = ("_job",)


class UsageError(Exception):
    """A usage error: exit 2, code ``invalid_argument``, with an optional ``reason``."""

    def __init__(self, message: str, reason: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason


class _Parser(argparse.ArgumentParser):
    """ArgumentParser that raises instead of printing usage and exiting."""

    def error(self, message: str) -> NoReturn:
        raise UsageError(message)


def _actor(value: str) -> str:
    if not ACTOR_RE.fullmatch(value):
        raise argparse.ArgumentTypeError("must match ^(human|auto):[A-Za-z0-9._@-]{1,64}$")
    return value


def _decision_id(value: str) -> str:
    if not DECISION_ID_RE.fullmatch(value):
        raise argparse.ArgumentTypeError("must match ^[A-Za-z0-9._:@/-]{1,128}$")
    return value


def _hook(value: str) -> str:
    name, sep, command = value.partition("=")
    if not sep or name not in HOOK_NAMES or not command:
        names = ", ".join(HOOK_NAMES)
        raise argparse.ArgumentTypeError(f"must be NAME=CMD with NAME one of {names}")
    return value


def _add_global_flags(parser: argparse.ArgumentParser, *, suppress: bool) -> None:
    """Add the global flags. On a subparser (``suppress``) unset flags stay unset, so a value
    given before the command is not overwritten by the subparser's defaults."""

    def default(value: Any) -> Any:
        return argparse.SUPPRESS if suppress else value

    parser.add_argument(
        "--json", action="store_true", default=default(False), help="emit JSON output"
    )
    parser.add_argument("--config", metavar="PATH", default=default(None), help="config file")
    parser.add_argument("--verbose", action="store_true", default=default(False))
    parser.add_argument("--quiet", action="store_true", default=default(False))
    parser.add_argument(
        "--dry-run", action="store_true", default=default(False), help="print what would happen"
    )
    parser.add_argument(
        "--yes", action="store_true", default=default(False), help="caller already confirmed"
    )
    parser.add_argument("--actor", type=_actor, metavar="ACTOR", default=default(None))
    parser.add_argument(
        "--decision-id",
        type=_decision_id,
        action="append",
        metavar="ID",
        default=default(None),
    )
    parser.add_argument(
        "--hook",
        type=_hook,
        action="append",
        metavar="NAME=CMD",
        default=default(None),
        help="add a hook for this invocation",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog=PROG, description=DESCRIPTION, allow_abbrev=False)
    parser.add_argument("--version", action="version", version=f"{PROG} {__version__}")
    _add_global_flags(parser, suppress=False)
    sub = parser.add_subparsers(dest="command", metavar="<command>", required=True)

    def command(name: str, help_text: str | None = None) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_text, allow_abbrev=False)
        _add_global_flags(p, suppress=True)
        return p

    p = command("start", "claim a ticket and launch an implement agent")
    p.add_argument("key", nargs="?", metavar="KEY")
    p.add_argument("--auto", action="store_true", help="the cron form: take the top candidate")
    p.add_argument("--board", metavar="B")
    p.add_argument("--skill", metavar="S")
    p.add_argument("--mode", choices=MODES)
    p.add_argument("--sandbox", metavar="LEVEL")

    p = command("resume", "continue the agent of an unfinished work item")
    p.add_argument("key", metavar="KEY")
    p.add_argument("--mode", choices=MODES)
    p.add_argument("--prompt-file", metavar="F", help="answer file, or -")

    p = command("sync", "read every tool and apply the status map")
    p.add_argument("key", nargs="?", metavar="KEY")

    p = command("list", "list work items")
    p.add_argument("--board", metavar="B")
    p.add_argument("--phase", action="append", metavar="P")
    p.add_argument("--needs-attention", action="store_true")
    p.add_argument("--label", action="append", metavar="k=v")
    p.add_argument("--pr", metavar="PR")
    p.add_argument("--all", action="store_true")

    p = command("show", "show one work item")
    p.add_argument("key", metavar="KEY")

    p = command("stop", "end ticket-work's activity on a ticket")
    p.add_argument("key", metavar="KEY")

    for name, text in (("link", "link a pull request"), ("unlink", "unlink a pull request")):
        p = command(name, text)
        p.add_argument("key", metavar="KEY")
        p.add_argument("pr", metavar="PR")

    p = command("pending", "list pending confirmations")
    p.add_argument("--all", action="store_true")

    for name, text in (("confirm", "confirm a pending record"), ("reject", "reject one")):
        p = command(name, text)
        p.add_argument("id", metavar="ID")

    p = command("cron", "install or remove the managed crontab block")
    p.add_argument("action", choices=("install", "uninstall"))
    p.add_argument("--sync-interval", choices=INTERVALS, metavar="D")
    p.add_argument("--with-start", action="store_true")
    p.add_argument("--start-interval", choices=INTERVALS, metavar="D")

    p = command("export", "print audit records as JSON lines")
    p.add_argument("--since", metavar="T")
    p.add_argument("--after-seq", type=int, metavar="N")
    p.add_argument("--to", metavar="PATH")

    p = command("prune", "delete finished work items")
    p.add_argument("--older-than", metavar="D")
    p.add_argument("--item", metavar="KEY")

    p = command("validate", "check the configuration and the sibling tools")
    p.add_argument("--probe", action="store_true")

    p = command("_job", "internal")
    # argparse has no public way to hide a subcommand: drop its help entry (the parser stays).
    sub._choices_actions.pop()  # pyright: ignore[reportPrivateUsage]
    p.add_argument("work_id", metavar="WORK_ID")

    return parser


def _check_combinations(args: argparse.Namespace) -> None:
    """Cross-flag rules that need no other tool or state."""
    if args.quiet and args.verbose:
        raise UsageError("--quiet and --verbose cannot be combined", "invalid_combination")
    if args.hook and args.command not in HOOK_COMMANDS:
        raise UsageError(f"--hook is not accepted by {args.command}")
    if args.command == "start" and args.auto:
        if args.key is not None:
            raise UsageError("start --auto takes no KEY", "invalid_combination")
        if args.yes:
            raise UsageError("start --auto takes no --yes", "invalid_combination")
    if args.command == "prune" and args.item is not None and args.older_than is not None:
        raise UsageError("--item and --older-than cannot be combined", "invalid_combination")
    # TODO(#6): --board without queue_board, and the `human_only` checks that need the
    # resolved actor, need the config and the TTY check.


def error_envelope(
    code: str,
    message: str,
    *,
    reason: str | None = None,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The `--json` error envelope (schemas/cli/error.json)."""
    return {
        "error": {
            "code": code,
            "message": message,
            "reason": reason,
            "details": details or {},
            "tool": None,
            "lower_code": None,
            "lower_error": None,
            "hook": None,
            "hook_stderr": None,
            "decision_ids": [],
        }
    }


def _fail(
    exit_code: int,
    code: str,
    message: str,
    *,
    reason: str | None,
    details: dict[str, Any] | None,
    as_json: bool,
) -> int:
    if as_json:
        text = json.dumps(error_envelope(code, message, reason=reason, details=details))
        print(text)
        print(text, file=sys.stderr)
    else:
        suffix = f" ({reason})" if reason else ""
        # TODO(#7): route untrusted text through the output sanitizer.
        print(f"{PROG}: error: {code}{suffix}: {message}", file=sys.stderr)
    return exit_code


def _not_implemented(args: argparse.Namespace) -> int:
    return _fail(
        EXIT_INTERNAL,
        "internal",
        f"command '{args.command}' is not implemented yet",
        reason="not_implemented",
        details={"command": args.command},
        as_json=args.json,
    )


# Command name -> handler. Each later issue replaces its entry; the handler gets the parsed
# arguments and returns the exit code.
HANDLERS: dict[str, Callable[[argparse.Namespace], int]] = {
    name: _not_implemented for name in (*PUBLIC_COMMANDS, *INTERNAL_COMMANDS)
}


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    try:
        args = build_parser().parse_args(arguments)
        _check_combinations(args)
    except UsageError as exc:
        return _fail(
            EXIT_USAGE,
            "invalid_argument",
            str(exc),
            reason=exc.reason,
            details=None,
            as_json="--json" in arguments,
        )
    return HANDLERS[args.command](args)
