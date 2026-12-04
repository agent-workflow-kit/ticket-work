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

VALUE_FLAGS = frozenset({"--config", "--site", "--actor", "--decision-id", "--hook"})
GROUPS: dict[str, frozenset[str]] = {
    "ticketctl": frozenset({"sprint", "sprints", "fields", "attachment", "sites"}),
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
# The same commands with --dry-run, where the schema differs.
DRY_RUN_COMMANDS: dict[str, dict[tuple[str, ...], tuple[str, str]]] = {
    "agent-spawn": {
        ("launch",): ("launch-dry-run", "default"),
        ("teardown",): ("teardown-dry-run", "default"),
    },
}
# ticket-queue ``next --claim`` prints the claimed candidate.
CLAIM_NEXT = ("next", "claim")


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
    if "--dry-run" in argv and command in DRY_RUN_COMMANDS.get(tool, {}):
        return DRY_RUN_COMMANDS[tool][command]
    if tool == "ticket-queue" and command == ("next",) and "--claim" in argv:
        return CLAIM_NEXT
    return COMMANDS[tool].get(command)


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


def schema_problem(tool: str, stem: str, instance: Any) -> str | None:
    """The first violation of the pinned ``cli/<stem>.json`` by ``instance``, or ``None``."""
    from jsonschema import Draft202012Validator

    schema = json.loads((SCHEMAS / tool / "cli" / f"{stem}.json").read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema, registry=_registry(tool))
    errors = sorted(validator.iter_errors(instance), key=lambda e: list(e.path))
    if not errors:
        return None
    first = errors[0]
    where = "/".join(str(p) for p in first.path) or "<root>"
    return f"{tool} cli/{stem}.json at {where}: {first.message[:200]}"


def load_sample(tool: str, stem: str, case: str) -> Any:
    path = SAMPLES / tool / stem / f"{case}.json"
    return json.loads(path.read_text(encoding="utf-8"))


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


def _emit(
    control: Path, seq: int, tool: str, code: int, stdout: str, stderr: str, problem: str | None
) -> int:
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
        payload = load_sample(tool, stem, case)
    if stem is None:
        stem = (default_sample(tool, command, argv) or ("", ""))[0] or None
    problem = None
    if action.get("validate", True):
        if stem is None:
            problem = "no schema known for this payload: give schema= or validate=False"
        else:
            problem = schema_problem(tool, stem, payload)
    if problem is not None:
        return _emit(control, seq, tool, EXIT_VIOLATION, "", f"fake {tool}: {problem}\n", problem)
    text = json.dumps(payload) + "\n"
    return _emit(control, seq, tool, code, text, "", None)


def _answer_error(tool: str, action: dict[str, Any], control: Path, seq: int) -> int:
    envelope = {"error": action["body"]}
    problem = None
    if action.get("validate", True):
        problem = schema_problem(tool, "error", envelope)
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


def _kill_caller(control: Path) -> None:
    """SIGKILL the process that started this fake, only when it armed itself with the token."""
    token = (
        (control / "crash_token").read_text(encoding="utf-8")
        if (control / "crash_token").exists()
        else None
    )
    if token is None or os.environ.get(CRASH_TOKEN_ENV) != token:
        sys.stderr.write("fake: crash requested but the caller carries no armed token\n")
        sys.exit(EXIT_NOT_ARMED)
    os.kill(os.getppid(), signal.SIGKILL)


def main(tool: str, control_dir: str) -> None:
    control = Path(control_dir)
    argv = sys.argv[1:]
    command = command_of(tool, argv)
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
    if "--json" not in argv:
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
    crash = rule.get("crash") if rule else None
    action = rule.get("action") if rule else None
    if crash == "before":
        _kill_caller(control)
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
        _kill_caller(control)
    sys.exit(code)
