"""Test side of the fake sibling binaries: install them, inject faults, read the call log.

``FakeTools(root)`` writes one executable wrapper per sibling into ``<root>/bin`` (each wrapper
runs ``tests/fakebin/fakecore.py`` with the interpreter of the tests, so no ``env`` lookup of
``python3`` on the PATH is needed) and keeps its control files in ``<root>/control``. A test puts
``fakes.bin`` first on the PATH of the process under test, or names a wrapper in ``tools.*``, and
adds faults with the methods below. See ``tests/fakebin/fakecore.py`` for what each fault does.
"""

from __future__ import annotations

import json
import os
import secrets
import signal
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tests.fakebin import fakecore

TOOLS = tuple(fakecore.COMMANDS)
FAKEBIN_DIR = Path(fakecore.__file__).resolve().parent


@dataclass(frozen=True)
class Call:
    """One call a fake received, with what it answered (``exit`` is ``None`` while unfinished,
    for a hanging fake)."""

    seq: int
    tool: str
    command: tuple[str, ...]
    argv: tuple[str, ...]
    stdin: str
    pid: int
    ppid: int
    start_time: str | None
    rule: int | None
    exit: int | None
    stdout: str
    stderr: str
    violation: str | None


def error_body(tool: str, code: str, message: str, **fields: Any) -> dict[str, Any]:
    """A complete error body for ``tool``: ``fields`` override the schema-required defaults."""
    return {"code": code, "message": message, **fakecore.ERROR_DEFAULTS[tool], **fields}


class FakeTools:
    def __init__(self, root: Path) -> None:
        self.bin = root / "bin"
        self.control = root / "control"
        self.bin.mkdir(parents=True)
        self.control.mkdir(parents=True)
        self._rules: list[dict[str, Any]] = []
        self._token = secrets.token_hex(16)
        for tool in TOOLS:
            wrapper = self.bin / tool
            wrapper.write_text(
                f"#!{sys.executable}\n"
                "import sys\n"
                f"sys.path.insert(0, {str(FAKEBIN_DIR)!r})\n"
                "import fakecore\n"
                f"fakecore.main({tool!r}, {str(self.control)!r})\n",
                encoding="utf-8",
            )
            wrapper.chmod(0o755)
        self._write_rules()

    def path(self, tool: str) -> str:
        """The absolute path of the wrapper of ``tool`` (for ``tools.<name>``)."""
        return str(self.bin / tool)

    # --- faults -------------------------------------------------------------------------------

    def _write_rules(self) -> None:
        (self.control / "rules.json").write_text(json.dumps(self._rules), encoding="utf-8")

    def _add(
        self,
        tool: str | None,
        command: str | None,
        action: dict[str, Any] | None,
        *,
        nth: int | None = None,
        argv_has: tuple[str, ...] = (),
        crash: str | None = None,
        first: bool = False,
    ) -> None:
        """Add a rule. ``nth`` counts, over the whole call log (by rule index), the calls that
        match the rule's tool, command and ``argv_has``: it never restarts, not even after
        ``reset_rules()``."""
        rule: dict[str, Any] = {
            "tool": tool,
            "command": command.split() if command else None,
            "nth": nth,
            "argv_has": list(argv_has),
            "action": action,
            "crash": crash,
        }
        if first:  # an override of an answer that was set earlier
            self._rules.insert(0, rule)
        else:
            self._rules.append(rule)
        self._write_rules()

    def respond(
        self,
        tool: str,
        command: str | None = None,
        *,
        payload: Any = None,
        sample: str | None = None,
        code: int = 0,
        schema: str | None = None,
        validate: bool = True,
        nth: int | None = None,
        argv_has: tuple[str, ...] = (),
        first: bool = False,
    ) -> None:
        """Answer with ``payload`` (validated against ``schemas/cli/<schema>.json``, default the
        command's own) or with the named ``sample`` (``"<stem>/<case>"``) and exit ``code``."""
        action: dict[str, Any] = {"kind": "output", "code": code, "validate": validate}
        if payload is not None:
            action["payload"] = payload
        if sample is not None:
            action["sample"] = sample
        if schema is not None:
            action["schema"] = schema
        self._add(tool, command, action, nth=nth, argv_has=argv_has, first=first)

    def fail_exit(
        self,
        tool: str,
        code: int,
        command: str | None = None,
        *,
        stdout: str = "",
        stderr: str = "",
        nth: int | None = None,
        argv_has: tuple[str, ...] = (),
        first: bool = False,
    ) -> None:
        """Exit with ``code`` and the given raw output (nothing is validated)."""
        action = {"kind": "exit", "code": code, "stdout": stdout, "stderr": stderr}
        self._add(tool, command, action, nth=nth, argv_has=argv_has, first=first)

    def fail_error(
        self,
        tool: str,
        code: int,
        error_code: str,
        message: str = "injected failure",
        command: str | None = None,
        *,
        validate: bool = True,
        nth: int | None = None,
        argv_has: tuple[str, ...] = (),
        first: bool = False,
        **fields: Any,
    ) -> None:
        """Exit with ``code`` and an error envelope whose ``code`` is ``error_code``."""
        body = error_body(tool, error_code, message, **fields)
        action = {"kind": "error", "code": code, "body": body, "validate": validate}
        self._add(tool, command, action, nth=nth, argv_has=argv_has, first=first)

    def hang(
        self,
        tool: str,
        command: str | None = None,
        *,
        ignore_sigterm: bool = False,
        nth: int | None = None,
        argv_has: tuple[str, ...] = (),
    ) -> None:
        """Never answer (the call times out); with ``ignore_sigterm`` only SIGKILL stops it."""
        action = {"kind": "timeout", "ignore_sigterm": ignore_sigterm}
        self._add(tool, command, action, nth=nth, argv_has=argv_has)

    def crash(
        self,
        when: str,
        tool: str | None = None,
        command: str | None = None,
        *,
        nth: int | None = None,
        argv_has: tuple[str, ...] = (),
        first: bool = False,
        payload: Any = None,
    ) -> None:
        """SIGKILL the caller of the matching call, ``"before"`` it has any effect or ``"after"``
        it answered (with ``payload``, unvalidated, when given). The caller must carry
        ``child_env()``."""
        assert when in ("before", "after")
        (self.control / "crash_token").write_text(self._token, encoding="utf-8")
        action = (
            None
            if payload is None
            else {"kind": "output", "code": 0, "validate": False, "payload": payload}
        )
        self._add(tool, command, action, nth=nth, argv_has=argv_has, crash=when, first=first)

    def reset_rules(self) -> None:
        """Forget every injected answer and fault (the call log stays).

        ``nth`` of a rule counts the calls of the whole call log that match the rule's filters
        (by rule index), not the calls since the rule was armed: after ``reset_rules()`` a rule
        armed again does not restart its count, so a second arming must continue the numbers
        (or answer by ``argv_has`` instead)."""
        self._rules.clear()
        self._write_rules()

    def child_env(self) -> dict[str, str]:
        """The variable that arms a crash for the process that carries it (and its fakes)."""
        return {fakecore.CRASH_TOKEN_ENV: self._token}

    # --- the call log -------------------------------------------------------------------------

    def calls(self, tool: str | None = None) -> list[Call]:
        path = self.control / "calls.jsonl"
        if not path.exists():
            return []
        starts: dict[int, dict[str, Any]] = {}
        ends: dict[int, dict[str, Any]] = {}
        for line in path.read_text(encoding="utf-8").splitlines():
            entry = json.loads(line)
            (starts if entry["event"] == "start" else ends)[entry["seq"]] = entry
        calls: list[Call] = []
        for seq in sorted(starts):
            s, e = starts[seq], ends.get(seq, {})
            calls.append(
                Call(
                    seq=seq,
                    tool=s["tool"],
                    command=tuple(s["command"]),
                    argv=tuple(s["argv"]),
                    stdin=s["stdin"],
                    pid=s["pid"],
                    ppid=s["ppid"],
                    start_time=s["start_time"],
                    rule=s["rule"],
                    exit=e.get("exit"),
                    stdout=e.get("stdout", ""),
                    stderr=e.get("stderr", ""),
                    violation=e.get("violation"),
                )
            )
        return [c for c in calls if tool is None or c.tool == tool]

    def violations(self) -> list[Call]:
        """Calls whose answer did not fit the pinned sibling schemas, or that had no sample."""
        return [c for c in self.calls() if c.violation not in (None, "hang_expired")]

    def stop_leftovers(self) -> None:
        """SIGKILL the fakes still running: exactly the PIDs this run logged, and only when the
        process still has the start time logged with it (a reused PID is left alone)."""
        for call in self.calls():
            if call.exit is not None or call.start_time is None:
                continue
            if fakecore._start_time(call.pid) != call.start_time:  # pyright: ignore[reportPrivateUsage]
                continue
            try:
                os.kill(call.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
