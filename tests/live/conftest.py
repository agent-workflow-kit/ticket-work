"""The live suite: real sibling tools, real hosts, read-only.

Every test here carries the ``live`` marker (``pytestmark``), so a default run deselects it and the
root conftest fails it when ``CI`` is set. ``make live`` runs exactly these tests.

The root conftest gives every test an empty PATH and a private HOME. A live test needs the user's
real tools and credentials, so this module captures the real environment once, at import (before
any fixture runs), and a live test hands it to the siblings explicitly (``gateway`` below). The
values are never printed, logged or recorded: only variable names could ever be listed.

Results: each live test ends as PASS, FAIL or SKIP with its reason (a ``SKIP`` names what is
missing), and may add facts with the ``evidence`` fixture. The run writes one machine-readable
file (``live-results.json`` in the working directory, or the path in ``TICKET_WORK_LIVE_RESULTS``)
and prints one ``LIVE <OUTCOME> <test id>`` line per test. Evidence must never hold a login, a
token, a credential URL or a ticket text.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from ticket_work.gateway import Gateway

# The environment of the person who started the run, captured before any fixture replaces it.
REAL_ENV: dict[str, str] = dict(os.environ)
REAL_PATH: str = REAL_ENV.get("PATH", "")

RESULTS_ENV = "TICKET_WORK_LIVE_RESULTS"
DEFAULT_RESULTS = "live-results.json"

_records: list[dict[str, Any]] = []


class Evidence:
    """Facts a live test observed, recorded next to its outcome."""

    def __init__(self) -> None:
        self.facts: dict[str, Any] = {}

    def add(self, key: str, value: Any) -> None:
        self.facts[key] = value


def tool_path(name: str) -> str:
    """The absolute path of an installed sibling or other program, or skip the test (a missing
    tool is never installed by the suite)."""
    found = shutil.which(name, path=REAL_PATH)
    if found is None:
        pytest.skip(f"{name} is not installed on PATH")
    return found


PROXY_NAMES = (
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "NO_PROXY",
    "https_proxy",
    "http_proxy",
    "no_proxy",
)
ALLOWED_EXACT = frozenset(
    {"HOME", "LANG", "TERM", "SSL_CERT_FILE", "NODE_EXTRA_CA_CERTS", "TMPDIR", *PROXY_NAMES}
)
ALLOWED_PREFIXES = ("XDG_", "ANTHROPIC_", "CLAUDE_")


def allowlisted_env() -> dict[str, str]:
    """An environment for a billed agent run: the real PATH, HOME and the model-provider and
    claude settings, but no forge or tracker token (GH_TOKEN, GITHUB_TOKEN, GITLAB_TOKEN, ...)."""
    env = {"PATH": REAL_PATH}
    for name, value in REAL_ENV.items():
        if name in ALLOWED_EXACT or name.startswith(ALLOWED_PREFIXES):
            env[name] = value
    return env


def proxy_env() -> dict[str, str]:
    """The proxy variables of the real environment (never their values in any output)."""
    return {n: REAL_ENV[n] for n in PROXY_NAMES if n in REAL_ENV}


@pytest.fixture
def real_env() -> dict[str, str]:
    """A copy of the real environment, for a child that needs the user's credentials."""
    return dict(REAL_ENV)


@pytest.fixture
def gateway(real_env: dict[str, str]) -> Gateway:
    """A gateway whose children see the real PATH and HOME (and so the siblings' own config)."""
    return Gateway(env=real_env, call_timeout=120.0)


@pytest.fixture
def evidence(request: pytest.FixtureRequest) -> Evidence:
    found = Evidence()
    request.node.live_evidence = found  # pyright: ignore[reportAttributeAccessIssue]
    return found


@pytest.fixture
def scratch() -> Iterator[Path]:
    """A private scratch directory under the system temp directory, removed afterwards (a
    throwaway repository for an agent run lives here)."""
    path = Path(tempfile.mkdtemp(prefix="ticket-work-live-"))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


@pytest.fixture
def run_tracked() -> Callable[..., Any]:
    """Run a program and return it with its process group recorded: the child is its own group
    leader, its PID is noted in the test's evidence, and the group is signalled (that exact id,
    never a pattern) when the call times out."""
    from tests.live.runner import run_tracked as impl

    return impl


def _scrubbed(excinfo: pytest.ExceptionInfo[BaseException] | None) -> str:
    """A short failure reason. The tests' own assertion messages carry only exit codes, error
    codes and schema paths, so the first line of those is kept; any other exception (which could
    echo tool output) is recorded by type only."""
    if excinfo is None:
        return ""
    if excinfo.errisinstance((AssertionError, pytest.fail.Exception)):
        lines = str(excinfo.value).splitlines()
        return f"{excinfo.typename}: {lines[0][:200]}" if lines else excinfo.typename
    return excinfo.typename


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[None]) -> Iterator[None]:
    outcome = yield
    report = outcome.get_result()
    if item.get_closest_marker("live") is None:
        return
    if report.when == "teardown" and report.failed:
        for record in _records:
            if record["test"] == item.nodeid:
                record["outcome"] = "FAIL"
                record["reason"] = "teardown error"
                break
        else:
            _records.append(
                {
                    "test": item.nodeid,
                    "outcome": "FAIL",
                    "reason": "teardown error",
                    "seconds": round(report.duration, 2),
                    "evidence": {},
                }
            )
        return
    if report.when == "call" or (report.when == "setup" and report.outcome != "passed"):
        if report.skipped:
            status = "SKIP"
            reason = (
                report.longrepr[2] if isinstance(report.longrepr, tuple) else str(report.longrepr)
            )
            reason = reason.removeprefix("Skipped: ")
        elif report.failed:
            status, reason = "FAIL", _scrubbed(call.excinfo)
        else:
            status, reason = "PASS", ""
        facts = getattr(item, "live_evidence", None)
        _records.append(
            {
                "test": item.nodeid,
                "outcome": status,
                "reason": reason,
                "seconds": round(report.duration, 2),
                "evidence": facts.facts if facts is not None else {},
            }
        )


def pytest_terminal_summary(terminalreporter: Any) -> None:
    if not _records:
        return
    terminalreporter.section("live results")
    for record in _records:
        line = f"LIVE {record['outcome']} {record['test']}"
        if record["reason"]:
            line += f" -- {record['reason']}"
        terminalreporter.write_line(line)


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    if not _records:
        return
    target = Path(REAL_ENV.get(RESULTS_ENV) or DEFAULT_RESULTS)
    target.write_text(json.dumps(_records, indent=2, sort_keys=True) + "\n", encoding="utf-8")
