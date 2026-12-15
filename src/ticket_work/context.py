"""The invocation context: configuration, actor, terminal, and the checks that need them.

These are the argument checks of docs/interface.md that cannot be made by the parser alone
(exit 2: ``invalid_config``, ``invalid_combination``, ``human_only``).
"""

from __future__ import annotations

import argparse
import os
from dataclasses import dataclass
from typing import Any

from . import actor as actor_module
from .config import Config, ConfigError, load_config
from .gateway import Gateway
from .statedir import StateError, state_dir_path
from .store import DB_FILE, Store


class ContextError(Exception):
    """A usage error found while building the context: exit 2 with ``reason``."""

    def __init__(self, message: str, reason: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.reason = reason
        self.details = details or {}


@dataclass(frozen=True)
class Context:
    """``config`` is ``None`` only for ``validate`` with an invalid config, whose error is then
    in ``config_error``, which validate reports as problems."""

    config: Config | None
    config_error: ConfigError | None
    actor: str
    tty: bool
    gateway: Gateway | None = None

    @property
    def human(self) -> bool:
        return actor_module.is_human(self.actor)

    def open_store(self) -> Store:
        """The state store of this configuration's ``instance``; ``StateError`` when the state
        directory is unsafe, newer than this tool, or was created for another instance."""
        assert self.config is not None
        return Store.open(self.config.data["instance"])

    def open_store_if_exists(self) -> Store | None:
        """For read-only commands: the store, or ``None`` when no state database exists yet.
        Nothing is created (no directory, no database file)."""
        assert self.config is not None
        try:
            os.lstat(state_dir_path() / DB_FILE)
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError as exc:
            raise StateError("state_io", "cannot inspect the state directory") from exc
        return Store.open(self.config.data["instance"], create=False)


def _config_context_error(exc: ConfigError) -> ContextError:
    return ContextError(str(exc), "invalid_config", exc.details())


def build_context(args: argparse.Namespace) -> Context:
    """Load the config, resolve the actor and apply the config- and actor-dependent checks."""
    config: Config | None = None
    config_error: ConfigError | None = None
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        if args.command != "validate":
            raise _config_context_error(exc) from exc
        config_error = exc
    tty = actor_module.has_terminal()
    me_name = config.data["me"]["name"] if config is not None else "user"
    context = Context(
        config=config,
        config_error=config_error,
        actor=actor_module.resolve_actor(args.actor, me_name, tty=tty),
        tty=tty,
        gateway=Gateway.from_config(config.data) if config is not None else None,
    )
    _check_human_only(args, context)
    _check_boards(args, context)
    return context


def _human_only(what: str) -> ContextError:
    return ContextError(f"{what} needs a human actor", "human_only")


def _check_human_only(args: argparse.Namespace, context: Context) -> None:
    command = args.command
    if command == "browse" and not context.human:
        # an auto: actor, or no --actor and no terminal on stdin and stderr (an explicit human
        # --actor has no stderr requirement)
        raise ContextError(
            "browse needs a human actor: pass --actor human:NAME, or run it with stdin and "
            "stderr on a terminal",
            "human_only",
        )
    if args.yes and not context.human:
        raise _human_only("--yes")
    if command == "sync" and args.early and context.human:
        # a person at a terminal runs plain `sync`; an event never opens the dialog
        raise ContextError("sync --early needs an auto: actor", "invalid_combination")
    if command in ("link", "unlink") and not context.human:
        raise _human_only(command)
    if command == "prune" and args.item is not None and not context.human:
        raise _human_only("prune --item")
    if command == "cron" and getattr(args, "actor", None) is not None and not context.human:
        # An explicit automation actor never edits the crontab. Without --actor the default
        # `auto:unknown` of a run without a terminal is allowed: a harness runs the installer so.
        raise _human_only("cron " + args.action + " with an auto: actor")
    if command in ("confirm", "reject") and not (context.human and (args.yes or context.tty)):
        raise ContextError(
            f"{command} needs a human actor at a terminal, or --yes with a human actor",
            "human_only",
        )
    # `stop` of a merged or failed item (a dismissal) needs a human actor too; the phase is known
    # only from the store, so `stop.Stop` checks it (exit 2 `human_only`).


def _check_boards(args: argparse.Namespace, context: Context) -> None:
    board = getattr(args, "board", None)
    if board is None or context.config is None:
        return
    boards: dict[str, Any] = context.config.data["boards"]
    if board not in boards:
        raise ContextError(
            f"--board {board!r} is not a configured board", "invalid_combination", {"board": board}
        )
    if args.command == "start" and not boards[board].get("queue_board"):
        raise ContextError(
            f"--board {board!r} needs boards.{board}.queue_board in the config",
            "invalid_combination",
            {"board": board, "key": f"boards.{board}.queue_board"},
        )
