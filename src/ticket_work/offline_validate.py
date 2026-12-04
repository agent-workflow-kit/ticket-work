"""``validate`` without ``--probe``: the checks that need no other tool and no network.

docs/interface.md, export, prune and validate. This module builds the result object
(schemas/cli/validate.json) from the configuration and the local file system. It runs no
subprocess and never creates a file or directory. The checks that call a sibling tool (installed
and minimum versions, sites, ``wtctl locate``, ``ticket-queue validate``, ``--probe``) belong to
the full validate, TODO(#22).
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import Config, ConfigError
from .sanitize import sanitize_text
from .statedir import state_dir_path

MAX_MESSAGE = 1024
PROBE_NOT_IMPLEMENTED = (
    "--probe checks run no sibling tool yet; only the offline checks were made (TODO(#22))"
)


@dataclass(frozen=True)
class ValidateResult:
    """``payload`` has the shape of schemas/cli/validate.json; ``ok`` is false when
    ``problems`` is not empty (the CLI then prints the error envelope instead)."""

    payload: dict[str, Any]

    @property
    def problems(self) -> list[dict[str, Any]]:
        return self.payload["problems"]

    @property
    def warnings(self) -> list[dict[str, Any]]:
        return self.payload["warnings"]


def _note(code: str, message: str, *, board: str | None = None) -> dict[str, Any]:
    return {"code": code, "message": message[:MAX_MESSAGE], "board": board, "tool": None}


def config_problems(error: ConfigError) -> list[dict[str, Any]]:
    """One problem per violation, each naming its configuration key."""
    if not error.errors:
        text = f"{error.key}: {error}" if error.key else str(error)
        return [_note("invalid_config", text)]
    return [
        _note("invalid_config", f"{item.get('key') or error.key}: {item.get('message', '')}")
        for item in error.errors
    ]


def check_jobs_dir(state_dir: Path) -> dict[str, Any] | None:
    """``<state dir>/jobs`` exists as a private directory of this user, or could be created:
    the nearest existing ancestor is a directory this user may write to. Nothing is created."""
    jobs = state_dir / "jobs"
    try:
        info = os.lstat(jobs)
    except FileNotFoundError:
        return _check_creatable(jobs)
    except OSError:
        return _note("jobs_dir_unusable", "the jobs directory cannot be inspected")
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        return _note("jobs_dir_unusable", "the jobs directory is not a plain directory")
    if info.st_uid != os.geteuid():
        return _note("jobs_dir_unusable", "the jobs directory belongs to another user")
    if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        return _note("jobs_dir_unusable", "the jobs directory is writable by group or others")
    if not os.access(jobs, os.R_OK | os.W_OK | os.X_OK):
        return _note("jobs_dir_unusable", "the jobs directory is not usable by this user")
    return None


def _check_creatable(jobs: Path) -> dict[str, Any] | None:
    ancestor = jobs.parent
    while True:
        try:
            info = os.lstat(ancestor)
        except FileNotFoundError:
            if ancestor.parent == ancestor:
                break
            ancestor = ancestor.parent
            continue
        except OSError:
            break
        if stat.S_ISDIR(info.st_mode) and os.access(ancestor, os.W_OK | os.X_OK):
            return None
        break
    return _note("jobs_dir_unusable", "the jobs directory does not exist and cannot be created")


def _board_problems(name: str, board: dict[str, Any]) -> list[dict[str, Any]]:
    # The schema makes `to` and `from` required inside a `started` rule, so the rule's absence
    # is the only way to lack them.
    if "started" in board.get("status_map", {}):
        return []
    return [
        _note(
            "board_started_missing",
            f"boards.{name}.status_map.started is required: a board without started.to and "
            "started.from cannot start a ticket",
            board=name,
        )
    ]


def _warnings(config: Config) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    pass_env: list[str] = config.get("jobs.pass_env", [])
    allowlist: list[str] = config.get("agent.env_allowlist", [])
    for name in dict.fromkeys(pass_env):
        if name in allowlist:
            out.append(
                _note(
                    "pass_env_overlap",
                    f"{name} is in jobs.pass_env and agent.env_allowlist: the job and the agent "
                    "both receive it",
                )
            )
    mode = config.get("agent.mode")
    if mode == "headless" and config.is_set("agent.setting_sources"):
        # TODO(#39): a board is also used unattended when `start --auto` is installed by cron.
        out.append(
            _note(
                "global_setting_sources_unattended",
                "agent.setting_sources applies to interactive runs only; unattended runs use "
                "[] unless repos.<id>.agent.setting_sources opts in",
            )
        )
    if mode == "interactive" and "TMUX" not in pass_env:
        out.append(
            _note(
                "pass_env_missing_tmux",
                "agent.mode is interactive and jobs.pass_env does not list TMUX: an "
                "interactive launch from a job may need it",
            )
        )
    return out


def validate_offline(
    config: Config | None,
    config_error: ConfigError | None,
    *,
    probe: bool = False,
    state_dir: Path | None = None,
) -> ValidateResult:
    """Run the offline checks. With an invalid configuration (``config`` is ``None``) the result
    carries one problem per violation and nothing else is checked."""
    problems: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    boards: list[dict[str, Any]] = []
    if config is None:
        assert config_error is not None
        problems.extend(config_problems(config_error))
    else:
        for name in sorted(config.data["boards"]):
            board = config.data["boards"][name]
            boards.append({"name": name, "site": board["site"], "repos_resolved": 0})
            problems.extend(_board_problems(name, board))
        found = check_jobs_dir(state_dir if state_dir is not None else state_dir_path())
        if found is not None:
            problems.append(found)
        warnings.extend(_warnings(config))
    if probe:
        warnings.append(_note("probe_not_implemented", PROBE_NOT_IMPLEMENTED))
    payload: dict[str, Any] = {
        "ok": not problems,
        # `probe` reports whether the probe checks ran; they run in the full validate.
        "probe": False,
        "tools": [],
        "boards": boards,
        "problems": problems,
        "warnings": warnings,
    }
    return ValidateResult(payload)


def render_text(
    result: ValidateResult, config: Config | None = None, *, verbose: bool = False
) -> list[str]:
    """The human-readable lines of a passing result; every line is sanitized."""
    lines = ["ticket-work validate: ok"]
    for board in result.payload["boards"]:
        lines.append(f"board {board['name']} (site {board['site']})")
    for warning in result.warnings:
        lines.append(f"warning {warning['code']}: {warning['message']}")
    if verbose and config is not None:
        lines.append("config files: " + (", ".join(str(f) for f in config.files) or "none"))
        lines.append("environment overrides: " + (", ".join(config.env_applied) or "none"))
    return [sanitize_text(line) for line in lines]
