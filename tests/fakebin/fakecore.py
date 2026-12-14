"""The engine behind the fake sibling binaries (ticketctl, ticket-queue, forgectl, agent-spawn,
jobsctl, wtctl).

A fake is a tiny wrapper script (written by ``tests/fakes.py``) that calls ``main(tool,
control_dir)``. It never imports ``ticket_work``: a fake that shared code with the code under test
would hide its bugs. It reads ``<control_dir>/rules.json`` (written by the test), keeps a call log
(``calls.jsonl``) and answers with, in this order, the first matching fault rule, else the default
sample of the command.

Every success output and every error envelope is validated against the sibling schemas pinned in
``tests/sibling_schemas/<tool>/`` (exit 97 with a message on stderr when it does not fit). A rule
may switch validation off to model a hostile or malformed lower tool.

Fault actions (``rule["action"]``): ``exit`` (a bare exit code), ``error`` (an error envelope and
an exit code), ``output`` (a payload or a sample and an exit code), ``timeout`` (never answer; the
fake logs its PID first). ``rule["crash"]`` is ``"before"`` (kill the calling process before this
call has any effect) or ``"after"`` (kill it once this call has answered), the "crash between two
calls" of the crash-window tests. A crash only fires when the caller's environment carries the
token the test armed (``FAKEBIN_CRASH_TOKEN``), so a fake can never kill a process that did not
ask for it.
"""

from __future__ import annotations

import fcntl
import json
import os
import signal
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

try:
    from . import tables
except ImportError:  # the wrapper scripts load this file as a top-level module
    import tables  # pyright: ignore[reportMissingImports]

HERE = Path(__file__).resolve().parent
SAMPLES = HERE / "samples"
SCHEMAS = HERE.parent / "sibling_schemas"

CRASH_TOKEN_ENV = "FAKEBIN_CRASH_TOKEN"
EXIT_USAGE = 2
EXIT_VIOLATION = 97
EXIT_NOT_ARMED = 98
EXIT_NO_SAMPLE = 99
# A fake that was told to hang still ends by itself, so a failed test leaves no process behind.
HANG_LIMIT_SECONDS = 120

VALUE_FLAGS = frozenset(
    {"--config", "--site", "--actor", "--decision-id", "--hook", "--timeout", "--expect-plan"}
)
GROUPS: dict[str, frozenset[str]] = {
    "ticketctl": frozenset({"sprint", "sprints", "fields", "sites", "link"}),
    "ticket-queue": frozenset({"cron"}),
    "forgectl": frozenset(),
    "agent-spawn": frozenset({"label", "cron"}),
    "jobsctl": frozenset({"label", "cron"}),
    "wtctl": frozenset({"label", "cron", "baseline"}),
}

# command words -> (schema stem under schemas/cli/, default case under samples/<tool>/<stem>/)
COMMANDS: dict[str, dict[tuple[str, ...], tuple[str, str]]] = {
    "ticketctl": {
        ("get",): ("get", "single"),
        ("whoami",): ("whoami", "provider"),
        ("sites", "resolve"): ("sites-resolve", "default"),
        ("sprints", "resolve"): ("sprints-resolve", "open"),
        ("transition",): ("transition", "ok"),
        ("transitions",): ("transitions", "default"),
        ("sprint", "add"): ("sprint-add", "ok"),
        ("sprint", "remove"): ("sprint-remove", "ok"),
        ("update",): ("update", "ok"),
        ("comment",): ("comment", "ok"),
    },
    "ticket-queue": {
        ("next",): ("next", "default"),
        ("claim",): ("claim", "default"),
        ("claims",): ("claims", "default"),
        ("release",): ("release", "default"),
        ("validate",): ("validate", "default"),
    },
    "forgectl": {
        ("prs",): ("prs", "github-open"),
        ("show",): ("show", "github-open"),
        ("whoami",): ("whoami", "github"),
        ("snapshot",): ("snapshot", "github-open"),
    },
    "agent-spawn": {
        ("launch",): ("launch", "done"),
        ("resume",): ("resume", "done"),
        ("wait",): ("wait", "done"),
        ("list",): ("list", "default"),
        ("show",): ("show", "parked"),
        ("label", "add"): ("label-add", "default"),
        ("label", "remove"): ("label-remove", "default"),
        ("teardown",): ("teardown", "default"),
    },
    "jobsctl": {
        ("add",): ("add", "default"),
        ("show",): ("show", "held"),
        ("cancel",): ("cancel", "default"),
        ("retry",): ("change", "default"),
        ("resolve",): ("change", "default"),
        ("capacity",): ("capacity", "default"),
    },
    "wtctl": {
        ("locate",): ("locate", "default"),
        ("show",): ("show", "default"),
    },
}
# The same commands with --dry-run, where the answer differs (each sibling's Output by exit code).
DRY_RUN_COMMANDS: dict[str, dict[tuple[str, ...], tuple[str, str]]] = {
    "ticketctl": {
        ("transition",): ("plan", "transition"),
        ("comment",): ("plan", "comment"),
        ("update",): ("plan", "update"),
        ("sprint", "add"): ("plan", "sprint_add"),
        ("sprint", "remove"): ("plan", "sprint_remove"),
    },
    "ticket-queue": {
        ("claim",): ("claim", "dry-run"),
        ("release",): ("release", "dry-run"),
    },
    "agent-spawn": {
        ("launch",): ("launch-dry-run", "default"),
        ("resume",): ("launch-dry-run", "resume"),
        ("teardown",): ("teardown-dry-run", "default"),
        ("label", "add"): ("label-add", "dry-run"),
        ("label", "remove"): ("label-remove", "dry-run"),
    },
    "jobsctl": {
        ("add",): ("add", "dry-run"),
        ("cancel",): ("cancel", "dry-run"),
        ("retry",): ("change", "dry-run"),
        ("resolve",): ("change", "dry-run"),
    },
}
# ticket-queue ``next --claim`` prints the claimed candidate.
CLAIM_NEXT = ("next", "claim")
CLAIM_NEXT_DRY_RUN = ("next", "claim-dry-run")


# Fields every error body of a tool needs beyond ``code`` and ``message`` (its error schema).
ERROR_DEFAULTS: dict[str, dict[str, Any]] = {
    "ticketctl": {
        "reason": None,
        "retryable": False,
        "retry_after_s": None,
        "outcome_unknown": False,
        "site": None,
        "key": None,
        "details": {},
    },
    "ticket-queue": {"reason": None},
    "forgectl": {},
    "agent-spawn": {
        "reason": None,
        "agent_id": None,
        "tool": None,
        "lower_code": None,
        "lower_error": None,
        "details": {},
        "candidates": [],
        "hook": None,
        "hook_stderr": None,
        "decision_ids": [],
    },
    "jobsctl": {},
    "wtctl": {},
}

# The file ``--result-file`` of agent-spawn launch, resume and wait names (set by ``main``).
_result_file: Path | None = None


def command_of(tool: str, argv: list[str]) -> tuple[str, ...]:
    words: list[str] = []
    skip = False
    for arg in argv:
        if skip:
            skip = False
        elif arg in VALUE_FLAGS:
            skip = True
        elif arg == "--":
            break
        elif not arg.startswith("-"):
            words.append(arg)
            if len(words) == 2 or words[0] not in GROUPS[tool]:
                break
    return tuple(words)


def default_sample(tool: str, command: tuple[str, ...], argv: list[str]) -> tuple[str, str] | None:
    """(schema stem, case) of the default answer of ``command``, or ``None`` when unknown."""
    flags = argv[: argv.index("--")] if "--" in argv else argv
    if tool == "ticket-queue" and command == ("next",) and "--claim" in flags:
        return CLAIM_NEXT_DRY_RUN if "--dry-run" in flags else CLAIM_NEXT
    if "--dry-run" in flags and command in DRY_RUN_COMMANDS.get(tool, {}):
        return DRY_RUN_COMMANDS[tool][command]
    if tool == "ticketctl" and command == ("get",) and _asks_for_comments(flags):
        return ("get", "comments")
    return COMMANDS[tool].get(command)


def _asks_for_comments(flags: list[str]) -> bool:
    if "--comments" in flags:
        return True
    for i, arg in enumerate(flags[:-1]):
        if arg == "--fields" and "comments" in flags[i + 1].split(","):
            return True
    return False


# --- schemas ---------------------------------------------------------------------------------


def _registry(tool: str) -> Any:
    from referencing import Registry, Resource
    from referencing.jsonschema import DRAFT202012

    registry: Any = Registry()
    for path in sorted((SCHEMAS / tool).rglob("*.json")):
        document = json.loads(path.read_text(encoding="utf-8"))
        registry = registry.with_resource(
            document["$id"], Resource.from_contents(document, default_specification=DRAFT202012)
        )
    return registry


def validator_for(tool: str, stem: str) -> Any:
    """The validator of the pinned ``cli/<stem>.json``. Only the formats whose checker is
    installed are checked (date, email, ipv4, ipv6, regex, uuid): date-time and uri need extra
    packages that this project does not depend on."""
    from jsonschema import Draft202012Validator

    schema = json.loads((SCHEMAS / tool / "cli" / f"{stem}.json").read_text(encoding="utf-8"))
    return Draft202012Validator(
        schema, registry=_registry(tool), format_checker=Draft202012Validator.FORMAT_CHECKER
    )


def schema_problem(tool: str, stem: str, instance: Any) -> str | None:
    """The first violation of the pinned ``cli/<stem>.json`` by ``instance``, or ``None``."""
    errors = sorted(validator_for(tool, stem).iter_errors(instance), key=lambda e: list(e.path))
    if not errors:
        return None
    first = errors[0]
    where = "/".join(str(p) for p in first.path) or "<root>"
    return f"{tool} cli/{stem}.json at {where}: {first.message[:200]}"


def load_sample(tool: str, stem: str, case: str) -> Any:
    path = SAMPLES / tool / stem / f"{case}.json"
    return json.loads(path.read_text(encoding="utf-8"))


# --- arguments that select what a sample shows ------------------------------------------------


def _flag_value(argv: list[str], flag: str) -> str | None:
    flags = argv[: argv.index("--")] if "--" in argv else argv
    for i, arg in enumerate(flags[:-1]):
        if arg == flag:
            return flags[i + 1]
    return None


def _strip_bodies(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip_bodies(v) for k, v in value.items() if k != "body"}  # pyright: ignore[reportUnknownVariableType]
    if isinstance(value, list):
        return [_strip_bodies(v) for v in value]  # pyright: ignore[reportUnknownVariableType]
    return value


def _select(tool: str, command: tuple[str, ...], argv: list[str], stem: str, sample: Any) -> Any:
    """The sample as the sibling would print it for the arguments that choose what is shown:
    ticketctl ``get --fields/--comments``, forgectl ``snapshot --no-bodies``, ``whoami --host``
    and ``prs --state/--limit/--author``."""
    if not isinstance(sample, dict):
        return sample
    data: dict[str, Any] = sample  # pyright: ignore[reportUnknownVariableType]
    if (tool, command) == ("ticketctl", ("get",)):
        fields = _flag_value(argv, "--fields")
        count = _flag_value(argv, "--comments")
        for ticket in data.get("tickets", []):
            comments = ticket.get("comments")
            if count is not None and count.isdigit() and isinstance(comments, dict):
                # ``get --comments N``: the newest N, oldest first.
                kept = comments["items"][-int(count) :] if int(count) else []
                comments["items"] = kept
                comments["truncated"] = comments["total"] > len(kept)
        if fields is not None:
            keep = {"key", "site", *fields.split(",")}
            data["tickets"] = [
                {k: v for k, v in t.items() if k in keep} for t in data.get("tickets", [])
            ]
    elif (tool, command) == ("ticketctl", ("sites", "resolve")) and "--project" in argv:
        data["key"] = None  # no ticket is named
    elif (tool, command) == ("forgectl", ("snapshot",)) and "--no-bodies" in argv:
        for part in ("reviews", "threads"):
            if part in data:
                data[part] = _strip_bodies(data[part])
    elif (tool, command) == ("forgectl", ("whoami",)):
        host = _flag_value(argv, "--host")
        if host is not None:
            data["hosts"] = [h for h in data.get("hosts", []) if h.get("host") == host]
    elif (tool, command) == ("forgectl", ("prs",)):
        items = data.get("items", [])
        state = _flag_value(argv, "--state")
        if state not in (None, "all"):
            items = [i for i in items if i.get("state") == state]
        author = _flag_value(argv, "--author")
        if author not in (None, "me"):
            items = [i for i in items if (i.get("author") or {}).get("login") == author]
        limit = _flag_value(argv, "--limit")
        if limit is not None and limit.isdigit():
            items = items[: int(limit)]
        data["items"] = items
    return data


# --- control directory -----------------------------------------------------------------------


@contextmanager
def _locked(control: Path) -> Iterator[None]:
    with open(control / "lock", "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def _append(control: Path, entry: dict[str, Any]) -> None:
    with open(control / "calls.jsonl", "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry) + "\n")


def _starts(control: Path) -> list[dict[str, Any]]:
    path = control / "calls.jsonl"
    if not path.exists():
        return []
    entries = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
    return [e for e in entries if e["event"] == "start"]


def _start_time(pid: int) -> str | None:
    """The start time field of ``/proc/<pid>/stat`` (Linux), so a later reader can tell this
    process from a different one that reused the PID."""
    try:
        text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return None
    return text.rsplit(")", 1)[1].split()[19]


def _matches(rule: dict[str, Any], tool: str, command: tuple[str, ...], argv: list[str]) -> bool:
    if rule.get("tool") not in (None, tool):
        return False
    wanted = rule.get("command")
    if wanted is not None and tuple(wanted) != command:
        return False
    return all(token in argv for token in rule.get("argv_has", []))


def _choose(
    control: Path, tool: str, command: tuple[str, ...], argv: list[str]
) -> tuple[int | None, dict[str, Any] | None]:
    """The first rule that applies to this call: its filters match and, with ``nth``, this is the
    nth call that matched them (counted over the call log)."""
    rules: list[dict[str, Any]] = _read_json(control / "rules.json", [])
    earlier = _starts(control)
    for index, rule in enumerate(rules):
        if not _matches(rule, tool, command, argv):
            continue
        seen = sum(
            1
            for e in earlier
            if _matches(rule, e["tool"], tuple(e["command"]), e["argv"])
            and index in e["considered"]
        )
        nth = rule.get("nth")
        if nth is None or nth == seen + 1:
            return index, rule
    return None, None


# --- answering -------------------------------------------------------------------------------


def _write_result_file(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` atomically (a temporary file in the same directory, then a
    rename) with mode 0600, as agent-spawn does for ``--result-file``."""
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.replace(temporary, path)


def _emit(
    control: Path, seq: int, tool: str, code: int, stdout: str, stderr: str, problem: str | None
) -> int:
    if _result_file is not None:
        _write_result_file(_result_file, stdout)
    sys.stdout.write(stdout)
    sys.stdout.flush()
    sys.stderr.write(stderr)
    sys.stderr.flush()
    _append(
        control,
        {
            "event": "end",
            "seq": seq,
            "exit": code,
            "stdout": stdout,
            "stderr": stderr,
            "violation": problem,
        },
    )
    return code


def _listed_since(item: dict[str, Any], since: str) -> bool:
    """An item with a real-looking time is kept when ``updated_at >= since``; one with a malformed
    or pre-1970 time is always kept, so a test can feed hostile values through the filter."""
    stamp = str(item.get("updated_at", ""))
    if len(stamp) < 20 or not stamp[:4].isdigit() or stamp[:4] < "1970":
        return True
    return stamp >= since


def _filter_updated_since(payload: Any, argv: list[str]) -> Any:
    """``forgectl prs --updated-since T`` lists the pull requests with ``updated_at >= T``
    (inclusive; the pinned timestamps compare as text)."""
    if "--updated-since" not in argv or not isinstance(payload, dict):
        return payload
    items = payload.get("items")
    index = argv.index("--updated-since") + 1
    if not isinstance(items, list) or index >= len(argv):
        return payload
    since = argv[index]
    kept = [i for i in items if not isinstance(i, dict) or _listed_since(i, since)]
    return {**payload, "items": kept}


def _answer_output(
    tool: str,
    command: tuple[str, ...],
    argv: list[str],
    action: dict[str, Any],
    control: Path,
    seq: int,
) -> int:
    code = int(action.get("code", 0))
    stem: str | None = action.get("schema")
    if "payload" in action:
        payload = action["payload"]
    else:
        if "sample" in action:
            stem, case = str(action["sample"]).split("/", 1)
        else:
            found = default_sample(tool, command, argv)
            if found is None:
                message = f"fake {tool}: no sample for command {' '.join(command)!r}\n"
                return _emit(control, seq, tool, EXIT_NO_SAMPLE, "", message, "no_sample")
            stem, case = found
        assert stem is not None
        payload = _select(tool, command, argv, stem, load_sample(tool, stem, case))
    if tool == "forgectl" and command == ("prs",):
        payload = _filter_updated_since(payload, argv)
    if stem is None:
        stem = (default_sample(tool, command, argv) or ("", ""))[0] or None
    problem = None
    if action.get("validate", True):
        if stem is None:
            problem = "no schema known for this payload: give schema= or validate=False"
        else:
            problem = schema_problem(tool, stem, payload)
            if problem is None:
                allowed = tables.shape_exits(tool, stem, payload)
                if allowed is not None and code not in allowed:
                    problem = (
                        f"{tool} {stem}: exit {code} does not go with this output {sorted(allowed)}"
                    )
    if problem is not None:
        return _emit(control, seq, tool, EXIT_VIOLATION, "", f"fake {tool}: {problem}\n", problem)
    text = json.dumps(payload) + "\n"
    return _emit(control, seq, tool, code, text, "", None)


def _error_exit_problem(tool: str, body: dict[str, Any], code: int) -> str | None:
    """Whether the error code, the exit code and the reason go together (each sibling's Exit
    codes table)."""
    error_code = body.get("code")
    if error_code in tables.NEVER_ENVELOPE.get(tool, frozenset()):
        return f"{tool}: {error_code} is printed as the normal object, never as an envelope"
    exits = tables.ERROR_EXITS[tool].get(str(error_code))
    if exits is None or code not in exits:
        return f"{tool}: error code {error_code!r} does not go with exit {code}"
    if code in tables.REASON_REQUIRED_EXITS[tool] and not body.get("reason"):
        return f"{tool}: exit {code} needs a reason"
    return None


def _answer_error(tool: str, action: dict[str, Any], control: Path, seq: int) -> int:
    envelope = {"error": action["body"]}
    problem = None
    if action.get("validate", True):
        problem = schema_problem(tool, "error", envelope) or _error_exit_problem(
            tool, action["body"], int(action["code"])
        )
    if problem is not None:
        return _emit(control, seq, tool, EXIT_VIOLATION, "", f"fake {tool}: {problem}\n", problem)
    message = str(action["body"].get("message", "error"))
    return _emit(
        control,
        seq,
        tool,
        int(action["code"]),
        json.dumps(envelope) + "\n",
        f"{tool}: error: {message}\n",
        None,
    )


def _hang(control: Path, seq: int, action: dict[str, Any]) -> int:
    if action.get("ignore_sigterm"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    deadline = time.monotonic() + HANG_LIMIT_SECONDS
    while time.monotonic() < deadline:
        time.sleep(0.05)
    _append(
        control,
        {
            "event": "end",
            "seq": seq,
            "exit": 0,
            "stdout": "",
            "stderr": "",
            "violation": "hang_expired",
        },
    )
    return 0


def _carries_token(pid: int, token: str) -> bool:
    """Whether process ``pid`` itself was started with the armed token in its environment (read
    from ``/proc``; where there is none, only the PID and start time checks count)."""
    try:
        data = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return not Path("/proc/self/environ").exists()
    return f"{CRASH_TOKEN_ENV}={token}".encode() in data.split(b"\0")


def _kill_caller(control: Path, parent: tuple[int, str | None]) -> None:
    """SIGKILL the process that started this fake, only when it armed itself with the token and
    is still the process this fake saw at its start: the same PID and start time (a fake whose
    caller died, and was reparented, kills nobody) and an environment with the token."""
    token = (
        (control / "crash_token").read_text(encoding="utf-8")
        if (control / "crash_token").exists()
        else None
    )
    if token is None or os.environ.get(CRASH_TOKEN_ENV) != token:
        sys.stderr.write("fake: crash requested but the caller carries no armed token\n")
        sys.exit(EXIT_NOT_ARMED)
    pid, start = parent
    if os.getppid() != pid or _start_time(pid) != start or not _carries_token(pid, token):
        sys.stderr.write("fake: crash requested but the caller is not the process that armed it\n")
        sys.exit(EXIT_NOT_ARMED)
    os.kill(pid, signal.SIGKILL)


# --- argv grammar ------------------------------------------------------------------------------


def grammar_problem(tool: str, command: tuple[str, ...], argv: list[str]) -> str | None:
    """Why the sibling would refuse ``argv`` as a usage error (exit 2), or ``None``."""
    spec = tables.GRAMMAR[tool].get(command)
    if spec is None:
        return f"unknown command {' '.join(command)!r}" if command else "no command"
    global_value, global_switch = tables.GLOBALS[tool]
    write_value, write_switch = (
        tables.WRITE_GLOBALS[tool] if spec.write else (frozenset(), frozenset())
    )
    values = global_value | write_value | spec.value
    switches = global_switch | write_switch | spec.switch
    present: set[str] = set()
    positionals: list[str] = []
    after: list[str] = []
    words = 0
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--":
            after = argv[i + 1 :]
            break
        if arg.startswith("-") and len(arg) > 1:
            name, equals, _ = arg.partition("=")
            if name in values:
                if not equals:
                    i += 1
                    if i >= len(argv):
                        return f"{name} needs a value"
            elif name in switches:
                if equals and name != "--override-escalation":
                    return f"{name} takes no value"
            elif not spec.open_flags:
                return f"unknown flag {name}"
            present.add(name)
        elif words < len(command) and arg == command[words]:
            words += 1
        else:
            positionals.append(arg)
        i += 1
    if tool == "agent-spawn" and command in (("launch",), ("resume",), ("list",)):
        problem = tables.spawn_problem(command, _flag_pairs(argv, values))
        if problem is not None:
            return problem
    pos, pairs_from = spec.pos, spec.pairs_from
    if spec.alt is not None and spec.alt[0] in present:
        _, pos, pairs_from = spec.alt
    least, most = pos
    if len(positionals) < least or (most >= 0 and len(positionals) > most and not spec.open_flags):
        return f"{len(positionals)} arguments, expected {least} to {most}"
    if pairs_from is not None:
        bad = [p for p in positionals[pairs_from:] if not tables.LABEL_PAIR.fullmatch(p)]
        if bad:
            return "a label is key=value"
    if spec.after_dashes and not after:
        return "no program after --"
    if {"--verbose", "--quiet"} <= present:
        return "--verbose with --quiet"
    return _flag_rule_problem(spec, present)


def _flag_pairs(argv: list[str], values: frozenset[str]) -> list[tuple[str, str | None]]:
    """Every flag of ``argv`` with its value (``None`` for a switch), up to ``--``."""
    out: list[tuple[str, str | None]] = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--":
            break
        if arg.startswith("-") and len(arg) > 1:
            name, equals, value = arg.partition("=")
            if name in values:
                if not equals:
                    i += 1
                    value = argv[i] if i < len(argv) else ""
                out.append((name, value))
            else:
                out.append((name, None))
        i += 1
    return out


def _flag_rule_problem(spec: tables.Cmd, present: set[str]) -> str | None:
    for flag in spec.required:
        if flag not in present:
            return f"{flag} is required"
    for group in spec.one_of:
        if len([f for f in group if f in present]) != 1:
            return f"exactly one of {', '.join(group)}"
    for group in spec.any_of:
        if not any(f in present for f in group):
            return f"one of {', '.join(group)} is required"
    for flag, other in spec.needs:
        if flag in present and other not in present:
            return f"{flag} needs {other}"
    if "--run-hooks" in present and "--dry-run" not in present:
        return "--run-hooks needs --dry-run"  # ticketctl: exit 2 invalid_combination
    if "--yes" in present and "--dry-run" not in present:
        for other in spec.yes_needs:
            if other not in present:
                return f"--yes needs {other}"
    for one, two in spec.exclusive:
        if one in present and two in present:
            return f"{one} with {two}"
    return None


def _usage(control: Path, seq: int, tool: str, message: str, violation: str) -> int:
    """A usage error: exit 2 with the tool's envelope (when it fits the schema), logged as a
    violation so a test that did not mean to misuse the tool fails."""
    body = {
        "code": tables.USAGE_CODE[tool],
        "message": f"fake {tool}: {message}",
        **ERROR_DEFAULTS[tool],
    }
    if 2 in tables.REASON_REQUIRED_EXITS[tool]:
        body["reason"] = "invalid_argument"
    envelope = {"error": body}
    text = json.dumps(envelope) + "\n" if schema_problem(tool, "error", envelope) is None else ""
    return _emit(control, seq, tool, EXIT_USAGE, text, f"fake {tool}: {message}\n", violation)


def _version(tool: str) -> str:
    pin = (SCHEMAS / tool / "PIN").read_text(encoding="utf-8").split()[0]
    return pin.removeprefix("v")


def _prescan_result_file(tool: str, command: tuple[str, ...], argv: list[str]) -> Path | None:
    """The ``--result-file`` of agent-spawn launch, resume and wait, found in the raw argv so a
    usage error is written to it too."""
    if tool != "agent-spawn" or command not in (("launch",), ("resume",), ("wait",)):
        return None
    flags = argv[: argv.index("--")] if "--" in argv else argv
    for i, arg in enumerate(flags):
        if arg.startswith("--result-file="):
            return Path(arg.partition("=")[2])
        if arg == "--result-file" and i + 1 < len(flags):
            return Path(flags[i + 1])
    return None


def main(tool: str, control_dir: str) -> None:
    global _result_file
    control = Path(control_dir)
    argv = sys.argv[1:]
    # --version and --help print plain text, without --json, and never touch the call log.
    own = argv[: argv.index("--")] if "--" in argv else argv
    if "--version" in own or "--help" in own or "-h" in own:
        sys.stdout.write(f"{tool} {_version(tool)}\n")
        sys.exit(0)
    command = command_of(tool, argv)
    parent = (os.getppid(), _start_time(os.getppid()))
    stdin_text = "" if sys.stdin is None or sys.stdin.isatty() else sys.stdin.read()
    with _locked(control):
        index, rule = _choose(control, tool, command, argv)
        seq = len(_starts(control)) + 1
        considered = [
            i
            for i, r in enumerate(_read_json(control / "rules.json", []))
            if _matches(r, tool, command, argv)
        ]
        _append(
            control,
            {
                "event": "start",
                "seq": seq,
                "tool": tool,
                "command": list(command),
                "argv": argv,
                "stdin": stdin_text,
                "pid": os.getpid(),
                "ppid": os.getppid(),
                "start_time": _start_time(os.getpid()),
                "cwd": os.getcwd(),
                "rule": index,
                "considered": considered,
            },
        )
    _result_file = _prescan_result_file(tool, command, argv)
    if "--json" not in own:
        sys.exit(
            _emit(
                control,
                seq,
                tool,
                EXIT_USAGE,
                "",
                f"fake {tool}: every call must carry --json\n",
                "no_json",
            )
        )
    problem = grammar_problem(tool, command, argv)
    if problem is not None:
        violation = (
            "unknown_command" if problem.startswith(("unknown command", "no command")) else "usage"
        )
        sys.exit(_usage(control, seq, tool, problem, violation))
    crash = rule.get("crash") if rule else None
    action = rule.get("action") if rule else None
    if crash == "before":
        _kill_caller(control, parent)
        sys.exit(0)
    if action is None:
        action = {"kind": "output"}
    kind = action["kind"]
    if kind == "timeout":
        sys.exit(_hang(control, seq, action))
    if kind == "exit":
        code = _emit(
            control,
            seq,
            tool,
            int(action["code"]),
            action.get("stdout", ""),
            action.get("stderr", ""),
            None,
        )
    elif kind == "error":
        code = _answer_error(tool, action, control, seq)
    else:
        code = _answer_output(tool, command, argv, action, control, seq)
    if crash == "after":
        _kill_caller(control, parent)
    sys.exit(code)
