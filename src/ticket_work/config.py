"""Configuration: files, drop-ins, environment overrides, validation and precedence.

docs/interface.md (Configuration, Environment variables) is normative and ``schemas/config.json``
is the one validation source. Precedence, highest first: flags, ``repos.<id>``, the closed list of
environment overrides, the global config (``config.yaml`` then ``config.d/*.yaml`` in lexical
order), the defaults.

Rules this module keeps:

- Only the closed list in ``ENV_OVERRIDES`` is read from the environment; every other variable
  is ignored, and nothing else of the environment mapping is read except ``XDG_CONFIG_HOME``
  (an absolute path; anything else is ignored). Without it the config directory is
  ``~/.config/ticket-work``, where ``~`` is the home directory ``Path.home()`` finds (``HOME``).
- Every failure is a ``ConfigError`` that names the key (or the file or variable). Values from
  the environment are never echoed, only the variable name.
- YAML is read with a closed loader: no aliases, anchors or merge keys, no duplicate keys, string
  keys only, finite numbers, one bounded file at a time. Files must be regular files (symbolic
  links are followed); any other kind, or a file that cannot be examined, is an error.
"""

from __future__ import annotations

import copy
import errno
import math
import os
import pwd
import re
import socket
import stat
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator
from jsonschema import validators as _jsonschema_validators
from jsonschema.exceptions import ValidationError, best_match

CONFIG_DIR_NAME = "ticket-work"
CONFIG_FILE_NAME = "config.yaml"
DROPIN_DIR_NAME = "config.d"
ENV_PREFIX = "TICKET_WORK_"
MAX_FILE_BYTES = 1024 * 1024
MAX_DROPINS = 256
MAX_REPORTED_ERRORS = 20
MAX_SHOWN = 120

# The closed list of environment overrides (docs/interface.md, Environment variables). The
# variable name is TICKET_WORK_<KEY> with the key upper-cased and its nesting joined with "__".
ENV_OVERRIDE_KEYS: tuple[str, ...] = (
    "me.name",
    "instance",
    "jobs.kill_grace",
    "sync.overlap",
    "sync.reread_open_after",
    "sync.pr_idle_after",
    "claim.ttl",
    "claim.renew_below",
    "pending.start_expiry",
    "pending.expiry",
    "retention.work",
    "retention.pending",
)
# Keys whose value is a number; every other listed key is a string.
_NUMERIC_ENV_KEYS = frozenset({"claim.renew_below"})
_NUMBER_RE = re.compile(r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)")


def env_name(key: str) -> str:
    """The variable of a dotted key: ``sync.overlap`` -> ``TICKET_WORK_SYNC__OVERLAP``."""
    return ENV_PREFIX + key.replace(".", "__").upper()


ENV_OVERRIDES: dict[str, str] = {env_name(key): key for key in ENV_OVERRIDE_KEYS}

# Keys a ``repos.<id>`` entry may override (docs/interface.md, Configuration).
REPO_OVERRIDE_PREFIXES = ("agent.", "cleanup.teardown", "restore_on_failure")

_INSTANCE_BAD = re.compile(r"[^A-Za-z0-9._-]")


class ConfigError(Exception):
    """Invalid configuration: exit 2, reason ``invalid_config``.

    ``key`` is the dotted config key (or ``None``), ``source`` the file, variable or flag the
    problem came from, ``errors`` every problem found (key, message) up to a cap.
    """

    def __init__(
        self,
        message: str,
        *,
        key: str | None = None,
        source: str | None = None,
        errors: list[dict[str, str]] | None = None,
    ) -> None:
        super().__init__(message)
        self.key = key
        self.source = source
        self.errors = errors or []

    def details(self) -> dict[str, Any]:
        out: dict[str, Any] = {"key": self.key, "source": self.source}
        if self.errors:
            out["errors"] = self.errors
        return out


# ----------------------------------------------------------------------------------------------
# Defaults


def _os_user() -> str:
    """The OS user name from the password database (never from the environment)."""
    try:
        name = pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        name = ""
    return _grammar_safe(name, fallback="user")


def _hostname() -> str:
    try:
        return socket.gethostname()
    except OSError:
        return ""


def _grammar_safe(value: str, *, fallback: str) -> str:
    """Lower-casing is the caller's job; this replaces characters outside ``[A-Za-z0-9._-]`` by
    ``-``, cuts to 64 and falls back when empty."""
    cleaned = _INSTANCE_BAD.sub("-", value)[:64]
    return cleaned or fallback


def default_instance(hostname: str | None = None) -> str:
    """The default ``instance``: the hostname lower-cased, characters outside
    ``[A-Za-z0-9._-]`` replaced by ``-``, cut to 64, ``host`` when empty."""
    return _grammar_safe((_hostname() if hostname is None else hostname).lower(), fallback="host")


def static_defaults() -> dict[str, Any]:
    """Defaults that do not depend on the machine (a fresh copy per call)."""
    return {
        "boards": {},
        "defaults": {"confirm": "ask"},
        "start": {"max_pending": 1, "scan_limit": 5},
        "pending": {"start_expiry": "24h", "expiry": "7d"},
        "claim": {"ttl": None, "renew_below": 0.5, "orphan_after": "15m"},
        "sync": {
            "overlap": "1h",
            "reread_open_after": "1h",
            "pr_idle_after": "14d",
            "call_timeout": "120s",
        },
        "agent": {
            "skill": "ticket-work:implement-ticket",
            "mode": "interactive",
            "sandbox": "off",
            "permission_profile": None,
            "env_allowlist": [],
            "plugin_dirs": [],
            "model": None,
            "timeout": None,
        },
        "jobs": {"enabled": True, "queue": "tickets", "pass_env": [], "kill_grace": "120s"},
        "cleanup": {"teardown": True},
        "restore_on_failure": True,
        "retention": {"work": "90d", "pending": "30d"},
        "hooks": {},
        "tools": {},
        "repos": {},
    }


def board_defaults() -> dict[str, Any]:
    return {
        "trusted_authors": [],
        "branch": {"types": {"default": "feat"}},
        "preconditions": [],
        "status_map": {},
        "link_comment": False,
    }


# `agent.setting_sources` has no static default: ``Config.setting_sources`` derives it from the
# run mode (interactive ["project"], unattended []).
DEFAULT_INTERACTIVE_SETTING_SOURCES = ("project",)


# ----------------------------------------------------------------------------------------------
# Schema


def _schema_path() -> Path:
    here = Path(__file__).resolve().parent
    for candidate in (
        here / "schemas" / "config.json",
        here.parent.parent / "schemas" / "config.json",
    ):
        if candidate.is_file():
            return candidate
    raise ConfigError(
        "the bundled schema schemas/config.json is missing", source="schemas/config.json"
    )


def _fullmatch_pattern(
    validator: Any, pattern: str, instance: Any, schema: Any
) -> Iterator[ValidationError]:
    """``pattern`` with whole-string semantics: the schema's anchored ``$`` would otherwise
    accept a trailing newline ("30m\\n")."""
    if validator.is_type(instance, "string") and not re.fullmatch(pattern, instance):
        yield ValidationError(f"{instance!r} does not match {pattern!r}")


def _is_integer(_checker: Any, instance: Any) -> bool:
    """JSON Schema's ``integer`` accepts 2.0; a config integer must be an int (never a bool)."""
    return isinstance(instance, int) and not isinstance(instance, bool)


_Validator = _jsonschema_validators.extend(
    Draft202012Validator,
    {"pattern": _fullmatch_pattern},
    type_checker=Draft202012Validator.TYPE_CHECKER.redefine("integer", _is_integer),
)
_VALIDATOR: Any = None


def _validator() -> Any:
    global _VALIDATOR
    if _VALIDATOR is None:
        import json

        schema = json.loads(_schema_path().read_text(encoding="utf-8"))
        _Validator.check_schema(schema)
        _VALIDATOR = _Validator(schema)
    return _VALIDATOR


def _show(value: object) -> str:
    """A short, escaped rendering of a value for a message (never raw control characters)."""
    try:
        text = repr(value)
    except (ValueError, OverflowError):  # an int beyond the interpreter's digit limit
        return "<number too large to show>"
    return text if len(text) <= MAX_SHOWN else text[: MAX_SHOWN - 3] + "..."


def _part(part: Any) -> str:
    """One path element, escaped when it holds unprintable characters and cut when long."""
    text = str(part)
    if not text.isprintable():
        text = text.encode("unicode_escape").decode("ascii")
    return text if len(text) <= 64 else text[:61] + "..."


def _dotted(path: list[Any] | tuple[Any, ...]) -> str:
    out = ""
    for part in path:
        if isinstance(part, int):
            out += f"[{part}]"
        else:
            out += ("." if out else "") + _part(part)
    return out


def _describe(error: ValidationError) -> list[tuple[str, str]]:
    """(key, message) pairs of one schema error; the key is the offending config key."""
    path = list(error.absolute_path)
    if "propertyNames" in error.schema_path and isinstance(error.instance, str):
        # The failing instance is a map key: report that key, not the map.
        path = [*path, error.instance]
    if error.validator == "additionalProperties" and error.validator_value is False:
        known = set(error.schema.get("properties", {}))  # type: ignore[union-attr]
        node = error.instance
        extra = sorted(str(k) for k in node if k not in known) if isinstance(node, dict) else []
        if extra:
            return [(_dotted([*path, k]), "unknown key") for k in extra]
        return [(_dotted(path), "unknown key")]
    key = _dotted(path)
    if error.validator == "type":
        wanted = error.validator_value
        wanted = " or ".join(wanted) if isinstance(wanted, list) else str(wanted)
        return [(key, f"must be of type {wanted}, got {_show(error.instance)}")]
    if error.validator == "enum":
        options = ", ".join(_show(v) for v in error.validator_value)  # type: ignore[union-attr]
        hint = ""
        if isinstance(error.instance, bool):
            hint = " (a bare on, off, yes or no is a YAML boolean: quote it)"
        return [(key, f"must be one of {options}, got {_show(error.instance)}{hint}")]
    if error.validator == "pattern":
        return [(key, f"has an invalid format, got {_show(error.instance)}")]
    if error.validator == "required":
        missing = [r for r in error.validator_value if r not in error.instance]  # type: ignore[union-attr]
        first = missing[0] if missing else "?"
        return [(_dotted([*path, first]), "is required")]
    message = error.message
    return [(key, message if len(message) <= 300 else message[:297] + "...")]


def validate_data(data: Any, *, source: str | None = None) -> None:
    """Validate a merged configuration against ``schemas/config.json``.

    Raises ``ConfigError`` naming the first offending key; ``errors`` lists every problem.
    """
    _check_finite(data, source)
    validator = _validator()
    errors = sorted(validator.iter_errors(data), key=lambda e: [str(p) for p in e.absolute_path])
    if not errors:
        return
    best = best_match(errors)
    ordered = ([best] if best is not None else []) + [e for e in errors if e is not best]
    seen: set[tuple[str, str]] = set()
    problems: list[dict[str, str]] = []
    for error in ordered:
        for key, message in _describe(error):
            if (key, message) in seen:
                continue
            seen.add((key, message))
            problems.append({"key": key, "message": message})
        if len(problems) >= MAX_REPORTED_ERRORS:
            problems = problems[:MAX_REPORTED_ERRORS]
            break
    first = problems[0]
    where = f" (in {source})" if source else ""
    text = f"invalid config: {first['key'] or '<top level>'}: {first['message']}{where}"
    raise ConfigError(text, key=first["key"] or None, source=source, errors=problems)


def _check_finite(node: Any, source: str | None, path: tuple[Any, ...] = ()) -> None:
    """Reject NaN, infinity (a JSON Schema bound check lets NaN through) and integers too large
    to report (their ``repr`` fails)."""
    if isinstance(node, int) and not isinstance(node, bool) and node.bit_length() > 63:
        key = _dotted(path)
        raise ConfigError(
            f"invalid config: {key}: number is out of range",
            key=key or None,
            source=source,
            errors=[{"key": key, "message": "number is out of range"}],
        )
    if isinstance(node, float) and not math.isfinite(node):
        key = _dotted(path)
        raise ConfigError(
            f"invalid config: {key}: must be a finite number",
            key=key or None,
            source=source,
            errors=[{"key": key, "message": "must be a finite number"}],
        )
    if isinstance(node, dict):
        for k, v in node.items():
            _check_finite(v, source, (*path, k))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            _check_finite(v, source, (*path, i))


# ----------------------------------------------------------------------------------------------
# YAML


class _ClosedLoader(yaml.SafeLoader):
    """SafeLoader without aliases, duplicate keys or non-string keys."""

    def compose_node(self, parent: Any, index: Any) -> Any:
        event: Any = self.peek_event()
        if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None) is not None:
            raise yaml.constructor.ConstructorError(
                None,
                None,
                "aliases and anchors are not allowed",
                event.start_mark,  # pyright: ignore[reportArgumentType]
            )
        return super().compose_node(parent, index)

    def construct_object(self, node: Any, deep: bool = False) -> Any:
        # PyYAML's scalar constructors raise plain ValueError, OverflowError and TypeError on
        # values such as a 5000-digit int, 2001-13-45 or `!!int abc`; the value is never echoed.
        try:
            return super().construct_object(node, deep=deep)
        except (yaml.YAMLError, RecursionError):
            raise  # already a config-level error, or handled by load_yaml_file
        except Exception:  # noqa: BLE001 - any scalar constructor failure (KeyError, ...)
            tag = str(node.tag).rsplit(":", 1)[-1]
            raise yaml.constructor.ConstructorError(
                None, None, f"invalid {tag} value", node.start_mark
            ) from None

    def construct_mapping(self, node: Any, deep: bool = False) -> dict[Any, Any]:
        if isinstance(node, yaml.MappingNode):
            seen: set[Any] = set()
            for key_node, _ in node.value:
                if key_node.tag == "tag:yaml.org,2002:merge":
                    raise yaml.constructor.ConstructorError(
                        None, None, "merge keys (<<) are not allowed", key_node.start_mark
                    )
                key = self.construct_object(key_node, deep=True)
                if not isinstance(key, str):
                    raise yaml.constructor.ConstructorError(
                        None,
                        None,
                        f"mapping keys must be strings, got {_show(key)} "
                        "(quote bare on, off, yes, no, null and numbers)",
                        key_node.start_mark,
                    )
                if key in seen:
                    raise yaml.constructor.ConstructorError(
                        None, None, f"duplicate key {_show(key)}", key_node.start_mark
                    )
                seen.add(key)
        return super().construct_mapping(node, deep=deep)


def _read_text(path: Path) -> str:
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_FILE_BYTES + 1)
    except OSError as exc:
        raise ConfigError(
            f"cannot read config file {path}: {exc.strerror or exc.__class__.__name__}",
            source=str(path),
        ) from exc
    if len(raw) > MAX_FILE_BYTES:
        raise ConfigError(
            f"config file {path} is larger than {MAX_FILE_BYTES} bytes", source=str(path)
        )
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ConfigError(f"config file {path} is not valid UTF-8", source=str(path)) from exc


def load_yaml_file(path: Path) -> dict[str, Any]:
    """Read one YAML file into a mapping (an empty file is an empty mapping)."""
    text = _read_text(path)
    try:
        data = yaml.load(text, Loader=_ClosedLoader)  # noqa: S506 - closed SafeLoader subclass
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        line = f" line {mark.line + 1}" if mark is not None else ""
        problem = getattr(exc, "problem", None) or exc.__class__.__name__
        if isinstance(exc, yaml.reader.ReaderError):
            # str(exc) would echo the offending character; the reason and position do not.
            problem = f"{exc.reason} at position {exc.position}"
        raise ConfigError(f"invalid YAML in {path}{line}: {problem}", source=str(path)) from exc
    except RecursionError as exc:
        raise ConfigError(f"config file {path} is nested too deeply", source=str(path)) from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(
            f"config file {path} must contain a mapping at the top level", source=str(path)
        )
    return data  # pyright: ignore[reportUnknownVariableType]


def deep_merge(base: dict[str, Any], over: Mapping[str, Any]) -> dict[str, Any]:
    """``over`` onto ``base``: mappings merge key by key, every other value (lists, scalars,
    null) replaces. Neither argument is modified."""
    out = copy.deepcopy(base)
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)  # pyright: ignore[reportUnknownArgumentType]
        else:
            out[key] = copy.deepcopy(value)
    return out


# ----------------------------------------------------------------------------------------------
# Locating files


def config_dir(env: Mapping[str, str]) -> Path:
    """``$XDG_CONFIG_HOME/ticket-work`` when that variable is an absolute path, else
    ``~/.config/ticket-work``."""
    xdg = env.get("XDG_CONFIG_HOME", "")
    base = Path(xdg) if xdg and os.path.isabs(xdg) else Path.home() / ".config"
    return base / CONFIG_DIR_NAME


def _classify(path: Path, *, key: str | None = None) -> str:
    """What ``path`` is once symbolic links are followed: ``"file"`` (a regular file),
    ``"missing"``, ``"broken_link"`` (a symbolic link whose target does not exist) or ``"other"``
    (a directory, FIFO, device, ...). Any other failure to examine it is a ``ConfigError``."""
    try:
        mode = os.stat(path).st_mode
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            try:
                os.lstat(path)
            except OSError:
                return "missing"
            return "broken_link"
        raise ConfigError(
            f"cannot examine {path}: {exc.strerror or exc.__class__.__name__}",
            key=key,
            source=str(path),
        ) from None
    return "file" if stat.S_ISREG(mode) else "other"


def _dropin_files(directory: Path) -> list[Path]:
    """``*.yaml`` files of ``config.d`` in lexical order; hidden files and other extensions are
    skipped. Everything else named ``*.yaml`` must be a regular file (after symbolic links): a
    broken link, a directory, a FIFO or a file that cannot be examined is an error."""
    try:
        entries = sorted(os.listdir(directory))
    except FileNotFoundError:
        return []
    except NotADirectoryError as exc:
        raise ConfigError(f"{directory} is not a directory", source=str(directory)) from exc
    except OSError as exc:
        raise ConfigError(
            f"cannot read {directory}: {exc.strerror or exc.__class__.__name__}",
            source=str(directory),
        ) from exc
    files: list[Path] = []
    for name in entries:
        if name.startswith(".") or not name.endswith(".yaml"):
            continue
        path = directory / name
        kind = _classify(path)
        if kind == "file":
            files.append(path)
        elif kind == "broken_link":
            raise ConfigError(f"drop-in {path} is a broken symbolic link", source=str(path))
        elif kind == "other":
            raise ConfigError(f"drop-in {path} is not a regular file", source=str(path))
    if len(files) > MAX_DROPINS:
        raise ConfigError(
            f"{directory} holds more than {MAX_DROPINS} drop-ins", source=str(directory)
        )
    return files


# ----------------------------------------------------------------------------------------------
# Environment overrides


def _env_value(key: str, name: str, raw: str) -> Any:
    if key in _NUMERIC_ENV_KEYS:
        if not _NUMBER_RE.fullmatch(raw):
            raise ConfigError(
                f"invalid config: {key}: environment variable {name} must be a number",
                key=key,
                source=name,
            )
        return float(raw)
    return raw


def apply_env_overrides(
    data: dict[str, Any], env: Mapping[str, str]
) -> tuple[dict[str, Any], tuple[str, ...]]:
    """Apply the closed list of environment overrides to ``data`` (already validated) and
    validate after each. Returns the new data and the variable names that were applied (names
    only, never values)."""
    out = data
    applied: list[str] = []
    for name, key in ENV_OVERRIDES.items():
        if name not in env:
            continue
        value = _env_value(key, name, env[name])
        candidate = deep_merge(out, _nest(key, value))
        try:
            validate_data(candidate)
            valid = True
        except ConfigError:
            valid = False
        if not valid:
            # Raised outside the handler so neither __cause__ nor __context__ holds the value's
            # own error message. Name the variable, never its value.
            raise ConfigError(
                f"invalid config: {key}: environment variable {name} is not valid for this key",
                key=key,
                source=name,
                errors=[{"key": key, "message": f"environment variable {name} is not valid"}],
            )
        out = candidate
        applied.append(name)
    return out, tuple(applied)


def _nest(key: str, value: Any) -> dict[str, Any]:
    node: Any = value
    for part in reversed(key.split(".")):
        node = {part: node}
    return node


# ----------------------------------------------------------------------------------------------
# The resolved configuration


@dataclass(frozen=True)
class Config:
    """A validated, resolved configuration.

    ``data`` holds every key with defaults filled in; ``explicit`` only what the files and the
    environment set (so a caller can tell a default from a choice); ``files`` are the files read
    in order; ``env_applied`` the names of the environment variables that took effect.
    """

    data: dict[str, Any]
    explicit: dict[str, Any]
    files: tuple[Path, ...] = ()
    env_applied: tuple[str, ...] = ()

    def get(self, key: str, default: Any = None) -> Any:
        """The value at a dotted key of the resolved global configuration."""
        node: Any = self.data
        for part in key.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]  # pyright: ignore[reportUnknownVariableType]
        return copy.deepcopy(node)

    def is_set(self, key: str) -> bool:
        """Whether a file or an environment variable set this key (a default does not count).

        API for #10 and #24 (e.g. the ``global_setting_sources_unattended`` notice); not used
        inside the loader.
        """
        node: Any = self.explicit
        for part in key.split("."):
            if not isinstance(node, dict) or part not in node:
                return False
            node = node[part]  # pyright: ignore[reportUnknownVariableType]
        return True

    def effective(self, key: str, *, repo_id: str | None = None, flag: Any = None) -> Any:
        """Precedence for one key: ``flag`` (when not ``None``), then ``repos.<repo_id>`` (only
        for the keys that table may override), then the environment, the global config and the
        defaults.

        ``key`` is a leaf key. ``agent.setting_sources`` is refused (``ValueError``): its value
        depends on the run mode, so ask ``setting_sources()``. With ``repo_id`` a section key
        such as ``agent`` is refused too, because the per-repository override is looked up per
        leaf; without ``repo_id`` a section is returned as is.
        """
        if key == "agent.setting_sources":
            raise ValueError("agent.setting_sources depends on the run mode: use setting_sources()")
        if flag is not None:
            return copy.deepcopy(flag)
        if repo_id is not None and isinstance(self.get(key), dict):
            raise ValueError(f"{key} is a section: ask for a leaf key")
        if repo_id is not None and key.startswith(REPO_OVERRIDE_PREFIXES):
            node: Any = self.data.get("repos", {}).get(repo_id, {})
            for part in key.split("."):
                if not isinstance(node, dict) or part not in node:
                    break
                node = node[part]  # pyright: ignore[reportUnknownVariableType]
            else:
                return copy.deepcopy(node)
        return self.get(key)

    def setting_sources(
        self, *, unattended: bool, repo_id: str | None = None, flag: list[str] | None = None
    ) -> list[str]:
        """The Claude setting sources of a run (Unattended runs (c)).

        Interactive: the per-repository value, else the global value, else ``["project"]``.
        Unattended: the per-repository value when set, else ``[]``; the global value never
        applies and an absent per-repository key is not an opt-in.
        """
        if flag is not None:
            return list(flag)
        repo = self.data.get("repos", {}).get(repo_id, {}) if repo_id is not None else {}
        per_repo = repo.get("agent", {}).get("setting_sources")
        if per_repo is not None:
            return list(per_repo)
        if unattended:
            return []
        global_value = self.get("agent.setting_sources")
        if global_value is not None:
            return list(global_value)
        return list(DEFAULT_INTERACTIVE_SETTING_SOURCES)

    def rule_confirm(self, rule: Mapping[str, Any]) -> str:
        """A status-map rule's confirm value: its own, else ``defaults.confirm``.

        API for the status-map work of #10 and #24; not used inside the loader.
        """
        return rule.get("confirm") or self.data["defaults"]["confirm"]


def _check_boards(data: dict[str, Any], source: str | None = None) -> None:
    """Rules JSON Schema cannot express: one board per site, no ``never`` for ``started``."""
    boards: dict[str, Any] = data.get("boards", {})
    owner: dict[str, str] = {}
    for name in sorted(boards):
        site = boards[name].get("site")
        if site in owner:
            key = f"boards.{name}.site"
            message = f"site {_show(site)} is already used by board {_show(owner[site])}"
            raise ConfigError(
                f"invalid config: {key}: {message}",
                key=key,
                source=source,
                errors=[{"key": key, "message": message}],
            )
        owner[site] = name
    default_confirm = data.get("defaults", {}).get("confirm", "ask")
    if default_confirm == "never":
        for name in sorted(boards):
            started = boards[name].get("status_map", {}).get("started")
            if started is not None and "confirm" not in started:
                key = f"boards.{name}.status_map.started.confirm"
                message = (
                    "must be ask or auto: it is unset and defaults.confirm is never, "
                    "which is not allowed for started"
                )
                raise ConfigError(
                    f"invalid config: {key}: {message}",
                    key=key,
                    source=source,
                    errors=[{"key": key, "message": message}],
                )


def _with_defaults(
    explicit: dict[str, Any], *, hostname: str | None, user: str | None
) -> dict[str, Any]:
    base = static_defaults()
    base["me"] = {"name": _os_user() if user is None else user}
    base["instance"] = default_instance(hostname)
    data = deep_merge(base, explicit)
    data["boards"] = {
        name: deep_merge(board_defaults(), board) for name, board in data["boards"].items()
    }
    return data


def load_config(
    path: str | os.PathLike[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    hostname: str | None = None,
    user: str | None = None,
) -> Config:
    """Load, merge, validate and resolve the configuration.

    ``path`` is ``--config``: it loads only that file (no drop-ins) and must exist. Without it,
    ``config.yaml`` (optional) and ``config.d/*.yaml`` (lexical order) of the config directory
    are merged. ``env`` defaults to the process environment; only ``XDG_CONFIG_HOME`` and the
    closed ``ENV_OVERRIDES`` are read from it. ``hostname`` and ``user`` replace the machine's
    values for the ``instance`` and ``me.name`` defaults (tests).
    """
    environ = os.environ if env is None else env
    files: list[Path] = []
    merged: dict[str, Any] = {}
    if path is not None:
        explicit_path = Path(path)
        kind = _classify(explicit_path, key="--config")
        if kind in ("missing", "broken_link"):
            raise ConfigError(
                f"--config file {explicit_path} does not exist",
                key="--config",
                source=str(explicit_path),
            )
        if kind == "other":
            raise ConfigError(
                f"--config file {explicit_path} is not a regular file",
                key="--config",
                source=str(explicit_path),
            )
        files.append(explicit_path)
    else:
        directory = config_dir(environ)
        main_file = directory / CONFIG_FILE_NAME
        main_kind = _classify(main_file)
        if main_kind == "broken_link":
            raise ConfigError(f"{main_file} is a broken symbolic link", source=str(main_file))
        if main_kind == "other":
            raise ConfigError(f"{main_file} is not a file", source=str(main_file))
        if main_kind == "file":
            files.append(main_file)
        files.extend(_dropin_files(directory / DROPIN_DIR_NAME))
    for file in files:
        merged = deep_merge(merged, load_yaml_file(file))
    source = ", ".join(str(f) for f in files) or None
    validate_data(merged, source=source)
    explicit, applied = apply_env_overrides(merged, environ)
    data = _with_defaults(explicit, hostname=hostname, user=user)
    _check_boards(data, source)
    return Config(data=data, explicit=explicit, files=tuple(files), env_applied=applied)


def schema_key_paths() -> list[str]:
    """Every dotted key path of the schema's top-level sections down to the keys that hold a
    value (not into the free-form maps ``boards``, ``hooks``, ``tools`` and ``repos``)."""
    schema: dict[str, Any] = _validator().schema
    paths: list[str] = []

    def walk(node: dict[str, Any], prefix: str) -> None:
        if "$ref" in node:
            node = schema["$defs"][node["$ref"].removeprefix("#/$defs/")]
        props: dict[str, Any] = node.get("properties") or {}
        if node.get("type") == "object" and props and prefix not in {"hooks", "tools", "repos"}:
            for name, child in props.items():
                walk(child, f"{prefix}.{name}" if prefix else name)
        else:
            paths.append(prefix)

    walk(schema, "")
    return paths
