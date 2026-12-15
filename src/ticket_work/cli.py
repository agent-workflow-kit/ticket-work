"""Command-line entry point for ticket-work.

This module owns the argument grammar (docs/interface.md, Commands and Global flags), the exit
code mapping and the error envelope. Every command is registered here; a command whose issue has
not landed yet exits 1 with the reason ``not_implemented``.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import signal
import sys
from collections.abc import Callable, Iterator
from typing import Any, NoReturn, TextIO

from . import (
    __version__,
    autoscan,
    cron,
    job,
    jobspec,
    linkcmd,
    listquery,
    pending,
    pendingcmd,
    prune,
    readside,
    resume,
    start,
    stop,
    sync,
)
from .browse import preflight as browse_preflight
from .browse import screen as browse_screen
from .config import ConfigError
from .context import Context, ContextError, build_context
from .hooks import Hooks
from .offline_validate import render_text, validate_offline
from .sanitize import sanitize_text
from .scope import PHASES
from .statedir import StateError, state_dir_path

PROG = "ticket-work"
DESCRIPTION = (
    "Own the lifecycle of a worked ticket: claim, transition, launch an implement "
    "agent, link the PR, and follow it to done."
)

EXIT_OK = 0
EXIT_INTERNAL = 1
EXIT_USAGE = 2
EXIT_INTERRUPTED = 130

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
    "browse",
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
# schemas/defs.json `decision_ids` maxItems.
MAX_DECISION_IDS = 16


class UsageError(Exception):
    """A usage error: exit 2, code ``invalid_argument``, with an optional ``reason``."""

    def __init__(self, message: str, reason: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason


class _Parser(argparse.ArgumentParser):
    """ArgumentParser that raises instead of printing usage and exiting."""

    def error(self, message: str) -> NoReturn:
        raise UsageError(message)


class _VisibleChoices(dict[str, argparse.ArgumentParser]):
    """Subcommand choices whose iteration, which argparse lists in "invalid choice", skips the
    internal commands; lookup, membership and `values()` still include them."""

    def __iter__(self) -> Iterator[str]:
        return (name for name in super().__iter__() if name not in INTERNAL_COMMANDS)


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
    given before the command is not overwritten by the subparser's defaults. The repeatable
    flags land in ``*_after`` there and `_merge_repeatable` joins them to the earlier values."""

    def default(value: Any) -> Any:
        return argparse.SUPPRESS if suppress else value

    suffix = "_after" if suppress else ""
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
        dest=f"decision_id{suffix}",
    )
    parser.add_argument(
        "--hook",
        type=_hook,
        action="append",
        metavar="NAME=CMD",
        default=default(None),
        dest=f"hook{suffix}",
        help="add a hook for this invocation",
    )


def _merge_repeatable(args: argparse.Namespace) -> None:
    """Join a repeatable flag given before the command with the one given after it."""
    for name in ("decision_id", "hook"):
        after = args.__dict__.pop(f"{name}_after", None)
        if after:
            setattr(args, name, [*(getattr(args, name) or []), *after])


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog=PROG, description=DESCRIPTION, allow_abbrev=False)
    parser.add_argument("--version", action="version", version=f"{PROG} {__version__}")
    _add_global_flags(parser, suppress=False)
    sub = parser.add_subparsers(dest="command", metavar="<command>", required=True)

    def command(name: str, help_text: str | None = None) -> argparse.ArgumentParser:
        # A `help` keyword, even None, adds a --help entry; leave it out to hide a command.
        if help_text is None:
            p = sub.add_parser(name, allow_abbrev=False)
        else:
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
    p.add_argument(
        "--early",
        action="store_true",
        help="started by an event: unattended, and nothing to do soon after a full run",
    )

    p = command("list", "list work items")
    p.add_argument("--board", metavar="B")
    p.add_argument("--phase", action="append", choices=PHASES, metavar="P")
    p.add_argument("--needs-attention", action="store_true")
    p.add_argument("--label", action="append", metavar="k=v")
    p.add_argument("--pr", metavar="PR")
    p.add_argument("--all", action="store_true")
    p.add_argument("--query", action="append", metavar="Q", help="a query (see docs/interface.md)")
    p.add_argument("--query-file", action="append", metavar="F", help="query file, or - (4 KiB)")

    p = command("show", "show one work item")
    p.add_argument("key", metavar="KEY")

    p = command("browse", "browse work items in a terminal interface (needs the tui extra)")
    p.add_argument("--focus", action="append", metavar="KEY", help="select this work item")
    p.add_argument("--query", action="append", metavar="Q", help="the initial query")
    p.add_argument("--result-file", action="append", metavar="PATH", help="write the result here")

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

    # No help text: argparse then lists no entry for it, which hides the internal command.
    p = command("_job")
    p.add_argument("work_id", metavar="WORK_ID")

    # Parsing uses the original name map; only the listing in error text changes.
    sub.choices = _VisibleChoices(sub.choices)  # pyright: ignore[reportAttributeAccessIssue]
    return parser


def _check_combinations(args: argparse.Namespace) -> None:
    """Cross-flag rules that need no other tool or state."""
    if args.quiet and args.verbose:
        raise UsageError("--quiet and --verbose cannot be combined", "invalid_combination")
    if args.decision_id and len(args.decision_id) > MAX_DECISION_IDS:
        raise UsageError(f"at most {MAX_DECISION_IDS} --decision-id values are accepted")
    if args.hook and args.command not in HOOK_COMMANDS:
        raise UsageError(f"--hook is not accepted by {args.command}")
    if args.command == "start" and args.auto:
        if args.key is not None:
            raise UsageError("start --auto takes no KEY", "invalid_combination")
        if args.yes:
            raise UsageError("start --auto takes no --yes", "invalid_combination")
    if args.command == "sync" and args.early:
        if args.key is not None:
            raise UsageError("sync --early takes no KEY", "invalid_combination")
        if args.dry_run:
            raise UsageError("sync --early takes no --dry-run", "invalid_combination")
    if args.command == "cron":
        if args.action == "uninstall" and (
            args.sync_interval or args.with_start or args.start_interval
        ):
            raise UsageError(
                "cron uninstall takes no interval or --with-start", "invalid_combination"
            )
        if args.start_interval and not args.with_start:
            raise UsageError("--start-interval needs --with-start", "invalid_combination")
    if args.command == "prune" and args.item is not None and args.older_than is not None:
        raise UsageError("--item and --older-than cannot be combined", "invalid_combination")
    if args.command == "list":
        refusal = listquery.check_sources(args)
        if refusal is not None:
            raise UsageError(*refusal)
    # The checks that need the config or the actor (--board, human_only) run in `context`.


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
    # An unwritable stream must not replace the computed exit code.
    if as_json:
        text = json.dumps(error_envelope(code, message, reason=reason, details=details))
        _print_quietly(text, sys.stderr)
        _print_quietly(text, sys.stdout)
    else:
        suffix = f" ({reason})" if reason else ""
        # The message may quote user input (an argument, a configuration key or value).
        line = sanitize_text(f"{PROG}: error: {code}{suffix}: {message}")
        _print_quietly(line, sys.stderr)
    return exit_code


def _print_quietly(text: str, stream: TextIO) -> None:
    try:
        print(text, file=stream)
    except OSError:
        pass


def _not_implemented(args: argparse.Namespace) -> int:
    return _fail(
        EXIT_INTERNAL,
        "internal",
        f"command '{args.command}' is not implemented yet",
        reason="not_implemented",
        details={"command": args.command},
        as_json=args.json,
    )


def _validate(args: argparse.Namespace) -> int:
    context = args.context
    result = validate_offline(
        context.config, context.config_error, probe=args.probe, gateway=context.gateway
    )
    if result.problems:
        first = result.problems[0]["message"]
        code = _fail(
            12,
            "lower_failed",
            f"validate found {len(result.problems)} problem(s); first: {first}",
            reason=None,
            details={"problems": result.problems, "warnings": result.warnings},
            as_json=args.json,
        )
        if not args.json:
            # The summary names the first problem; every problem follows, one line each.
            for problem in result.problems:
                line = sanitize_text(f"  {problem['code']}: {problem['message']}")
                _print_quietly(line, sys.stderr)
        return code
    if args.json:
        print(json.dumps(result.payload))
    elif not args.quiet:
        for line in render_text(result, context.config, verbose=args.verbose):
            print(line)
    return EXIT_OK


# Command name -> handler. Each later issue replaces its entry; the handler gets the parsed
# arguments and returns the exit code.
HANDLERS: dict[str, Callable[[argparse.Namespace], int]] = {
    name: _not_implemented for name in (*PUBLIC_COMMANDS, *INTERNAL_COMMANDS)
}


HANDLERS["validate"] = _validate


def _command(
    function: Callable[[argparse.Namespace], readside.Output],
) -> Callable[[argparse.Namespace], int]:
    """Run a command that returns its output (and reports a refusal by raising
    ``readside.CommandError``): print it here, the one place that prints."""

    def run(args: argparse.Namespace) -> int:
        try:
            output = function(args)
        except readside.CommandError as exc:
            return _fail(
                exc.exit_code,
                exc.code,
                str(exc),
                reason=exc.reason,
                details=exc.details,
                as_json=args.json,
            )
        if args.json and output.data is not None:
            print(json.dumps(output.data))
        else:
            for line in output.stdout:
                print(line)
        for line in output.stderr:
            _print_quietly(line, sys.stderr)
        return EXIT_OK

    return run


def _print_failure(exc: readside.CommandError, *, as_json: bool) -> int:
    """Print a refusal or failure. A ``start.Failure`` carries the whole envelope body (lower
    tool, lower error, hook), which is printed as it is."""
    body = getattr(exc, "body", None)
    if body is None:
        return _fail(
            exc.exit_code,
            exc.code,
            str(exc),
            reason=exc.reason,
            details=exc.details,
            as_json=as_json,
        )
    if as_json:
        text = json.dumps({"error": body})
        _print_quietly(text, sys.stderr)
        _print_quietly(text, sys.stdout)
    else:
        suffix = f" ({body['reason']})" if body.get("reason") else ""
        _print_quietly(
            sanitize_text(f"{PROG}: error: {body['code']}{suffix}: {body['message']}"), sys.stderr
        )
        if body.get("hook_stderr"):
            _print_quietly(sanitize_text(f"  {body['hook']}: {body['hook_stderr']}"), sys.stderr)
    return exc.exit_code


@contextlib.contextmanager
def _stop_children_on_signal() -> Iterator[None]:
    """SIGTERM and SIGHUP unwind the stack (``SystemExit``), so the gateway's own cleanup stops
    the sibling and hook process groups that this process started (they run in their own
    sessions and would not see the signal otherwise). The previous handlers come back after."""
    previous: dict[int, Any] = {}

    def handler(signum: int, frame: Any) -> NoReturn:
        raise SystemExit(128 + signum)

    for name in ("SIGTERM", "SIGHUP"):
        signum = getattr(signal, name, None)
        if signum is None:
            continue
        try:
            previous[signum] = signal.signal(signum, handler)
        except ValueError:  # not the main thread
            pass
    try:
        yield
    finally:
        for signum, old in previous.items():
            signal.signal(signum, old)


def build_start_services(
    args: argparse.Namespace, context: Context, *, create: bool = True
) -> start.Services:
    assert context.config is not None and context.gateway is not None
    state_dir = state_dir_path()
    store = context.open_store() if create and not args.dry_run else context.open_store_if_exists()
    hooks = Hooks(
        context.gateway, context.config.data, cli_hooks=args.hook or [], state_dir=state_dir
    )
    services = start.new_services(
        config=context.config,
        gateway=context.gateway,
        hooks=hooks,
        actor=context.actor,
        tty=context.tty,
        state_dir=state_dir,
        store=store,
        decision_ids=args.decision_id or [],
        executable=jobspec.executable_argv(sys.argv[0]),
    )
    # a start without jobsctl runs the job command in its own process (Start order step 11)
    services.foreground = job.ForegroundJob(services)
    return services


def _start(args: argparse.Namespace) -> int:
    context: Context = args.context
    request = start.StartRequest(
        key=args.key,
        auto=args.auto,
        board=args.board,
        skill=args.skill,
        mode=args.mode,
        sandbox=args.sandbox,
        dry_run=args.dry_run,
        yes=args.yes,
        config_path=args.config,
    )
    services = build_start_services(args, context)
    try:
        return _run_start(services, request, args)
    finally:
        if services.store is not None:
            services.store.close()


def _run_start(
    services: start.Services, request: start.StartRequest, args: argparse.Namespace
) -> int:
    if request.auto:
        return _run_runner(lambda: autoscan.run(services, request), args)
    return _run_runner(lambda: start.Start(services, request).run(), args)


def _run_runner(run: Callable[[], start.StartOutput], args: argparse.Namespace) -> int:
    # the handler stays active until the outbox is delivered: the hook groups of the delivery
    # run in their own sessions and are stopped only by the unwinding of this stack
    with _stop_children_on_signal():
        try:
            output = run()
        except start.Failure as exc:
            code = _print_failure(exc, as_json=args.json)
            _after_print(exc.after_print)
            return code
        except readside.CommandError as exc:
            return _print_failure(exc, as_json=args.json)
        except ConfigError as exc:
            return _fail(
                EXIT_USAGE,
                "invalid_argument",
                str(exc),
                reason="invalid_config",
                details=exc.details(),
                as_json=args.json,
            )
        return _print_start(output, args)


def _after_print(action: Callable[[], None]) -> None:
    try:
        action()
    except StateError:
        pass  # outbox delivery is retried by a later command; the exit code stands


def _print_start(output: start.StartOutput, args: argparse.Namespace) -> int:
    if args.json:
        print(json.dumps(output.data))
    elif not args.quiet:
        for line in output.lines:
            print(line)
    _after_print(output.after_print)
    return output.exit_code


HANDLERS["start"] = _start


def _job_command(args: argparse.Namespace) -> int:
    """``_job WORK_ID``: what a jobsctl job runs (output is not a contract)."""
    services = build_start_services(args, args.context, create=False)
    try:
        if services.store is None:
            return _print_failure(
                start.Failure.own(
                    20,
                    "refused",
                    "there is no work item store: this is not a current job",
                    reason="not_current_job",
                ),
                as_json=args.json,
            )
        command = job.JobCommand(services, args.work_id)
        with _stop_children_on_signal():
            try:
                code = command.run()
            except readside.CommandError as exc:
                return _print_failure(exc, as_json=args.json)
            except ConfigError as exc:
                return _fail(
                    EXIT_USAGE,
                    "invalid_argument",
                    str(exc),
                    reason="invalid_config",
                    details=exc.details(),
                    as_json=args.json,
                )
        if args.json:
            print(json.dumps({"job": {"exit_code": code, "outcome": command.outcome}}))
        elif not args.quiet:
            print(sanitize_text(f"job {args.work_id} ended: {command.outcome}"))
        return code
    finally:
        if services.store is not None:
            services.store.close()


HANDLERS["_job"] = _job_command


def _resume_command(args: argparse.Namespace) -> int:
    """``resume KEY``: continue the agent of an unfinished work item (a command on an existing
    store: nothing is created)."""
    try:
        answer = resume.read_answer(args.prompt_file)
    except readside.CommandError as exc:
        return _print_failure(exc, as_json=args.json)
    request = resume.ResumeRequest(
        key=args.key,
        mode=args.mode,
        prompt_file=args.prompt_file,
        dry_run=args.dry_run,
        config_path=args.config,
    )
    services = build_start_services(args, args.context, create=False)
    try:
        return _run_runner(lambda: resume.Resume(services, request, answer=answer).run(), args)
    finally:
        if services.store is not None:
            services.store.close()


HANDLERS["resume"] = _resume_command


def _no_store(key: str, args: argparse.Namespace) -> int:
    """A command on an existing store when there is none: a value that is not a key is exit 2
    (a refusal printed here, never a traceback), any other key is exit 10."""
    try:
        readside.parse_typed_key(key)
    except readside.CommandError as exc:
        return _print_failure(exc, as_json=args.json)
    return _print_failure(readside.not_found("work item"), as_json=args.json)


def _stop_command(args: argparse.Namespace) -> int:
    """``stop KEY``: a command on an existing store (nothing is created)."""
    services = build_start_services(args, args.context, create=False)
    try:
        if services.store is None:
            return _no_store(args.key, args)
        request = stop.StopRequest(
            key=args.key, dry_run=args.dry_run, yes=args.yes, config_path=args.config
        )
        return _run_runner(lambda: stop.Stop(services, request).run(), args)
    finally:
        if services.store is not None:
            services.store.close()


HANDLERS["stop"] = _stop_command


def _link_command(args: argparse.Namespace) -> int:
    """``link KEY PR`` and ``unlink KEY PR``: commands on an existing store."""
    services = build_start_services(args, args.context, create=False)
    try:
        if services.store is None:
            return _no_store(args.key, args)
        request = linkcmd.LinkRequest(key=args.key, pr=args.pr, dry_run=args.dry_run)
        runner = linkcmd.Link if args.command == "link" else linkcmd.Unlink
        return _run_runner(lambda: runner(services, request).run(), args)
    finally:
        if services.store is not None:
            services.store.close()


HANDLERS["link"] = _link_command
HANDLERS["unlink"] = _link_command


def _sync_command(args: argparse.Namespace) -> int:
    """``sync [KEY]``: the report goes to stdout; a failed step adds the error envelope on
    stderr (exit 12, or 1 when only internal failures happened)."""
    services = build_start_services(args, args.context)
    try:
        request = sync.SyncRequest(
            key=args.key, dry_run=args.dry_run, yes=args.yes, early=args.early
        )
        with _stop_children_on_signal():
            try:
                output = sync.Sync(services, request).run()
            except readside.CommandError as exc:
                return _print_failure(exc, as_json=args.json)
            except ConfigError as exc:
                return _fail(
                    EXIT_USAGE,
                    "invalid_argument",
                    str(exc),
                    reason="invalid_config",
                    details=exc.details(),
                    as_json=args.json,
                )
        if args.json:
            print(json.dumps(output.data))
        elif not args.quiet:
            for line in output.lines:
                print(line)
        if output.error is not None:
            _, code, message, details = output.error
            if args.json:
                _print_quietly(
                    json.dumps(error_envelope(code, message, reason=None, details=details)),
                    sys.stderr,
                )
            else:
                _print_quietly(sanitize_text(f"{PROG}: error: {code}: {message}"), sys.stderr)
        return output.exit_code
    finally:
        if services.store is not None:
            services.store.close()


HANDLERS["sync"] = _sync_command


def _pending_command(
    command: type[pendingcmd.Reject] | type[pendingcmd.Confirm],
) -> Callable[[argparse.Namespace], int]:
    """``confirm`` and ``reject``: a command on an existing store (nothing is created)."""

    def run(args: argparse.Namespace) -> int:
        services = build_start_services(args, args.context, create=False)
        try:
            if services.store is None:
                try:
                    pendingcmd.check_id(args.id)
                    raise pendingcmd.no_such_record()
                except start.Failure as exc:
                    return _print_failure(exc, as_json=args.json)
            arguments = pendingcmd.CommandArgs(
                id=args.id, yes=args.yes, dry_run=args.dry_run, config_path=args.config
            )
            return _run_runner(command(services, arguments).run, args)
        finally:
            if services.store is not None:
                services.store.close()

    return run


HANDLERS["pending"] = _command(pending.list_pending)
HANDLERS["confirm"] = _pending_command(pendingcmd.Confirm)
HANDLERS["reject"] = _pending_command(pendingcmd.Reject)
HANDLERS["list"] = _command(readside.list_items)
HANDLERS["show"] = _command(readside.show_item)
HANDLERS["export"] = _command(readside.export_audit)


def _browse_command(args: argparse.Namespace) -> int:
    """``browse``: the preflight (which builds its own context, in its own order), then the
    screen. A refusal is exit 2; the store's own failures reach `_run` as ``StateError``."""
    try:
        plan = browse_preflight.prepare(args)
    except browse_preflight.PreflightError as exc:
        return _fail(
            EXIT_USAGE,
            "invalid_argument",
            str(exc),
            reason=exc.reason,
            details=exc.details,
            as_json=args.json,
        )
    except KeyboardInterrupt:  # before the screen: the terminal is still in normal mode
        return EXIT_INTERRUPTED
    try:
        return browse_screen.run(plan)
    except KeyboardInterrupt:  # before the screen's own handlers are installed
        return EXIT_INTERRUPTED


HANDLERS["browse"] = _browse_command
HANDLERS["prune"] = _command(prune.prune_items)
HANDLERS["cron"] = _command(cron.cron_command)


# StateError reason -> (exit code, error code, error reason or None); docs/interface.md, Exit codes.
_STATE_EXITS: dict[str, tuple[int, str, str | None]] = {
    "unsafe_state_dir": (12, "lower_failed", "unsafe_state_dir"),
    "schema_newer": (12, "schema_newer", None),
    "instance_mismatch": (EXIT_USAGE, "invalid_argument", "invalid_config"),
    "busy": (20, "refused", "busy"),
}


def _state_failure(exc: StateError, *, as_json: bool) -> int:
    exit_code, code, reason = _STATE_EXITS.get(exc.reason, (EXIT_INTERNAL, "internal", exc.reason))
    details = {"key": "instance"} if exc.reason == "instance_mismatch" else None
    return _fail(exit_code, code, str(exc), reason=reason, details=details, as_json=as_json)


def parse_arguments(arguments: list[str]) -> argparse.Namespace:
    """Parse and check one invocation; raises `UsageError`."""
    args = build_parser().parse_args(arguments)
    _merge_repeatable(args)
    _check_combinations(args)
    return args


_VALUE_OPTIONS: frozenset[str] | None = None


def _value_options() -> frozenset[str]:
    """Every option string, global or per command, that takes a value."""
    global _VALUE_OPTIONS
    if _VALUE_OPTIONS is None:
        parser = build_parser()
        parsers = [parser]
        for action in parser._actions:  # pyright: ignore[reportPrivateUsage]
            if isinstance(action, argparse._SubParsersAction):  # pyright: ignore
                parsers.extend(action.choices.values())
        _VALUE_OPTIONS = frozenset(
            option
            for p in parsers
            for action in p._actions  # pyright: ignore[reportPrivateUsage]
            if action.nargs != 0 and not isinstance(action, argparse._SubParsersAction)  # pyright: ignore
            for option in action.option_strings
        )
    return _VALUE_OPTIONS


def wants_json(arguments: list[str]) -> bool:
    """Whether ``--json`` was given as a flag: before any ``--`` and not as an option's value.

    Used for usage errors, where no parsed namespace exists."""
    value_options = _value_options()
    skip = False
    for token in arguments:
        if token == "--":
            return False
        if skip:
            skip = False
        elif token == "--json":
            return True
        elif token in value_options:
            skip = True
    return False


def _flush_stream(stream: TextIO) -> None:
    """Flush a stream; when it cannot be written (a full disk, a closed pipe) discard the rest
    so the interpreter's exit flush does not replace the exit code with 120."""
    try:
        stream.flush()
    except OSError:
        try:
            os.dup2(os.open(os.devnull, os.O_WRONLY), stream.fileno())
        except (OSError, ValueError):
            pass


def _flush_streams() -> None:
    _flush_stream(sys.stdout)
    _flush_stream(sys.stderr)


def _run(arguments: list[str]) -> int:
    try:
        args = parse_arguments(arguments)
    except UsageError as exc:
        return _fail(
            EXIT_USAGE,
            "invalid_argument",
            str(exc),
            reason=exc.reason,
            details=None,
            as_json=wants_json(arguments),
        )
    try:
        # browse resolves its configuration and actor itself, inside its own preflight order
        args.context = None if args.command == "browse" else build_context(args)
    except ContextError as exc:
        return _fail(
            EXIT_USAGE,
            "invalid_argument",
            str(exc),
            reason=exc.reason,
            details=exc.details,
            as_json=args.json,
        )
    try:
        return HANDLERS[args.command](args)
    except StateError as exc:
        return _state_failure(exc, as_json=args.json)


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    try:
        code = _run(arguments)
    except OSError:
        code = EXIT_INTERNAL
    _flush_streams()
    return code
