"""``validate`` without ``--probe``: the checks that need no other tool and no network.

docs/interface.md, export, prune and validate. This module builds the result object
(schemas/cli/validate.json) from the configuration and the local file system. It runs no
subprocess and never creates a file or directory. The checks that call a sibling tool (installed
and minimum versions, sites, ``wtctl locate``, ``ticket-queue validate``, ``--probe``) belong to
``probe_checks`` (``validate --probe``).
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import bundle
from .config import Config, ConfigError
from .cron import start_installed
from .gateway import Gateway
from .preconditions import preconditions_from_config, validate_trusted_authors
from .probe_checks import run_probe
from .sanitize import sanitize_text
from .statedir import state_dir_path
from .statusmap import status_map_from_config

MAX_MESSAGE = 1024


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
        _note(
            "invalid_config",
            f"{item.get('key') or error.key}: {item.get('message', '')}",
            board=_board_of(item.get("key") or error.key),
        )
        for item in error.errors
    ]


def _board_of(key: str | None) -> str | None:
    """``boards.<name>.<rest>`` -> ``<name>``; any other key names no board."""
    parts = (key or "").split(".")
    return parts[1] if len(parts) >= 3 and parts[0] == "boards" and parts[1] else None


def _unusable(message: str) -> dict[str, Any]:
    return _note("jobs_dir_unusable", message)


def _check_private_dir(path: Path, what: str) -> dict[str, Any] | None:
    """The checks of ``statedir.open_state_dir`` on an existing ``path``: a plain directory (not
    a symbolic link) of this user that group and others cannot write. ``FileNotFoundError``
    propagates; the caller decides what a missing directory means."""
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        return _unusable(f"the {what} is not a plain directory")
    if info.st_uid != os.geteuid():
        return _unusable(f"the {what} belongs to another user")
    if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        return _unusable(f"the {what} is writable by group or others")
    return None


def check_jobs_dir(state_dir: Path) -> dict[str, Any] | None:
    """The state directory and ``<state dir>/jobs`` are, when they exist, private directories of
    this user (the rules of ``statedir.open_state_dir``); when they do not, they could be created:
    the nearest existing ancestor is a directory this user may write to. Nothing is created.
    Symbolic links above the state directory are followed."""
    jobs = state_dir / "jobs"
    state_exists = False
    try:
        found = _check_private_dir(state_dir, "state directory")
        if found is not None:
            return found
        state_exists = True
        found = _check_private_dir(jobs, "jobs directory")
        if found is not None:
            return found
        if not os.access(jobs, os.R_OK | os.W_OK | os.X_OK):
            return _unusable("the jobs directory is not usable by this user")
        return None
    except FileNotFoundError:
        # Either the state directory is missing (so is jobs) or only jobs is.
        return _check_creatable(jobs, missing_state=not state_exists)
    except (OSError, ValueError):
        return _unusable("the state or jobs directory cannot be inspected")


def _check_creatable(jobs: Path, *, missing_state: bool) -> dict[str, Any] | None:
    ancestor = jobs.parent.parent if missing_state else jobs.parent
    try:
        while True:
            try:
                info = os.stat(ancestor)  # follows symbolic links
            except FileNotFoundError:
                try:
                    os.lstat(ancestor)
                except FileNotFoundError:
                    if ancestor.parent == ancestor:
                        break
                    ancestor = ancestor.parent
                    continue
                break  # a dangling symbolic link is not walked past
            if stat.S_ISDIR(info.st_mode) and os.access(ancestor, os.W_OK | os.X_OK):
                return None
            break
    except (OSError, ValueError):
        pass
    return _unusable("the jobs directory does not exist and cannot be created")


def _board_problems(name: str, board: dict[str, Any], default_confirm: str) -> list[dict[str, Any]]:
    """The per-board config checks. The rule checks themselves (a ``started`` rule's ``from``
    and ``confirm``) are those of ``statusmap`` and ``config``; only the missing rule, which the
    status map does not treat as an error, is reported here."""
    found: list[dict[str, Any]] = []
    try:
        smap = status_map_from_config(name, board.get("status_map"), default_confirm)
        preconditions_from_config(name, board.get("preconditions"))
        validate_trusted_authors(name, board.get("trusted_authors", []))
    except ConfigError as error:
        return config_problems(error)
    if "started" not in smap.rules:
        found.append(
            _note(
                "board_started_missing",
                f"boards.{name}.status_map.started is required: a board without started.to and "
                "started.from cannot start a ticket",
                board=name,
            )
        )
    return found


def _bundle_problems(config: Config) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The bundled plugin (its skill marker) and the permission profile, and the skill name."""
    problems: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    try:
        plugin = bundle.plugin_dir()
        bundle.read_marker(plugin)
    except bundle.BundleError as error:
        problems.append(_note("plugin_unusable", f"the bundled plugin is unusable: {error.reason}"))
        plugin = None
    custom = config.get("agent.permission_profile")
    profile = Path(custom) if isinstance(custom, str) else None
    if profile is None and plugin is not None:
        profile = bundle.profile_path(plugin)
    if profile is not None:
        try:
            info = os.stat(profile)
            usable = stat.S_ISREG(info.st_mode) and os.access(profile, os.R_OK)
        except (OSError, ValueError):
            usable = False
        if not usable:
            what = "agent.permission_profile" if custom is not None else "the bundled profile"
            problems.append(_note("profile_unusable", f"{what} is not a readable regular file"))
    expected = f"{bundle.PLUGIN_NAME}:{bundle.SKILL_NAME}"
    skills = {config.get("agent.skill", expected)}
    for repo in (config.get("repos", {}) or {}).values():
        skill = (repo.get("agent") or {}).get("skill")
        if skill is not None:
            skills.add(skill)
    for skill in sorted(s for s in skills if s != expected):
        warnings.append(
            _note(
                "skill_name_mismatch",
                f"agent.skill {skill!r} is not the bundled {expected}: the run's skill marker is "
                "read from the bundled skill, so a run that loads another skill reports no valid "
                "artifact",
            )
        )
    return problems, warnings


def _warnings(config: Config, state_dir: Path) -> list[dict[str, Any]]:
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
    # A board is used unattended in headless mode and when `cron install --with-start` is on.
    unattended = mode == "headless" or start_installed(state_dir)
    if unattended and config.get("agent.setting_sources"):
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
    gateway: Gateway | None = None,
) -> ValidateResult:
    """Run the offline checks. With an invalid configuration (``config`` is ``None``) the result
    carries one problem per violation and nothing else is checked. Without ``probe`` no process is
    started; with it (and a valid configuration) ``probe_checks`` calls the sibling tools through
    ``gateway`` (default: one built from the configuration)."""
    problems: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    boards: list[dict[str, Any]] = []
    tools: list[dict[str, Any]] = []
    resolved: dict[str, int] = {}
    discovered: dict[str, str] = {}
    if config is None:
        assert config_error is not None
        problems.extend(config_problems(config_error))
    else:
        for name in sorted(config.data["boards"]):
            board = config.data["boards"][name]
            configured = board.get("sprint_board")
            boards.append(
                {
                    "name": name,
                    "site": board["site"],
                    "repos_resolved": 0,
                    "sprint_board": (
                        {"source": "configured", "board": configured} if configured else None
                    ),
                }
            )
            problems.extend(_board_problems(name, board, config.data["defaults"]["confirm"]))
        found = check_jobs_dir(state_dir if state_dir is not None else state_dir_path())
        if found is not None:
            problems.append(found)
        bundle_problems, bundle_warnings = _bundle_problems(config)
        problems.extend(bundle_problems)
        warnings.extend(bundle_warnings)
        warnings.extend(_warnings(config, state_dir if state_dir is not None else state_dir_path()))
        if probe:
            outcome = run_probe(config, gateway or Gateway.from_config(config.data))
            tools = outcome.tools
            resolved = outcome.repos_resolved
            discovered = outcome.sprint_boards
            problems.extend(outcome.problems)
            warnings.extend(outcome.warnings)
        for entry in boards:
            entry["repos_resolved"] = resolved.get(entry["name"], 0)
            if entry["name"] in discovered:  # only boards without a configured value are asked
                entry["sprint_board"] = {"source": "discovered", "board": discovered[entry["name"]]}
    payload: dict[str, Any] = {
        "ok": not problems,
        "probe": probe and config is not None,
        "tools": tools,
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
