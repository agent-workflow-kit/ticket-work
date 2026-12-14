"""Sibling versions and the headless haiku implement stub.

The agent run is billed: one tiny run on the cheapest model, capped in turns and time, in a
throwaway git repository under the system temp directory (no remote, no push). A tool that is not
installed skips its test; the suite never installs or authenticates anything.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from tests.live.conftest import REAL_PATH, Evidence, allowlisted_env, tool_path
from tests.live.runner import run_tracked
from ticket_work.gateway import TOOLS, Gateway
from ticket_work.probe_checks import parse_version

pytestmark = pytest.mark.live

HAIKU = "claude-haiku-5-5"
STUB_PROMPT = "Create a file named hello.txt containing the single word hello. Then stop."
THROWAWAY_ENV = "TICKET_WORK_LIVE_THROWAWAY_CONFIG"
THROWAWAY_KEY_ENV = "TICKET_WORK_LIVE_THROWAWAY_KEY"
THROWAWAY_CONFIRM_ENV = "TICKET_WORK_LIVE_THROWAWAY"


@pytest.mark.parametrize("tool", sorted(TOOLS))
def test_version_of_every_sibling_parses(tool: str, gateway: Gateway, evidence: Evidence) -> None:
    tool_path(tool)
    result = gateway.call(tool, ["--version"], check=False)
    assert result.exit_code == 0, f"{tool} --version exited {result.exit_code}"
    assert parse_version(result.stdout) is not None, "the --version line is not a version"
    evidence.add("version_line", result.stdout.strip().splitlines()[0])


def test_headless_haiku_implement_stub_through_claude_session(
    scratch: Path, evidence: Evidence
) -> None:
    """The run uses the real HOME because claude-session authenticates through the user's own
    claude login there; the environment is an allowlist without any forge or tracker token."""
    run_env = allowlisted_env()
    if not run_env.get("HOME"):
        pytest.skip("HOME is not set in the real environment (claude login not found)")
    binary = tool_path("claude-session")
    repo = scratch / "stub-repo"
    repo.mkdir()
    git = tool_path("git")
    private = {
        "PATH": REAL_PATH,
        "HOME": str(scratch / "githome"),
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
    }
    (scratch / "githome").mkdir()
    for args in (
        ["init", "-q"],
        [
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.invalid",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "init",
        ],
    ):
        made = run_tracked([git, *args], env=private, timeout=30, cwd=repo)
        assert made.code == 0, f"git {args[-1]} exited {made.code}"
    prompt = scratch / "prompt.md"
    prompt.write_text(STUB_PROMPT, encoding="utf-8")
    ran = run_tracked(
        [
            binary,
            "exec",
            "--mode",
            "headless",
            "--kind",
            "implement",
            "--model",
            HAIKU,
            "--max-turns",
            "3",
            "--timeout",
            "180s",
            "--cwd",
            str(repo),
            "--prompt-file",
            str(prompt),
            "--json",
        ],
        env=run_env,
        timeout=240,
    )
    evidence.add("pid", ran.pid)
    assert ran.code is not None, "the run timed out and its group was stopped"
    evidence.add("exit_code", ran.code)
    assert ran.code == 0, f"claude-session exited {ran.code}"
    outcome = json.loads(ran.stdout)
    evidence.add("outcome", outcome.get("outcome"))
    evidence.add("cost_usd", outcome.get("cost_usd"))
    evidence.add("report_implicit", (outcome.get("report") or {}).get("implicit"))
    assert (repo / "hello.txt").is_file()


def test_the_job_command_end_to_end_on_a_throwaway_project(
    real_env: dict[str, str], evidence: Evidence
) -> None:
    """``start`` of a ticket of a throwaway project through jobsctl, agent-spawn and
    claude-session. ``start --yes`` writes to a tracker and launches a billed agent, so it runs
    only when the owner names a throwaway project's config and ticket key AND confirms with
    ``TICKET_WORK_LIVE_THROWAWAY=yes``; nothing here ever points at a real project."""
    config = real_env.get(THROWAWAY_ENV)
    key = real_env.get(THROWAWAY_KEY_ENV)
    if not config or not key or real_env.get(THROWAWAY_CONFIRM_ENV) != "yes":
        pytest.skip(
            f"needs a throwaway project ({THROWAWAY_ENV}, {THROWAWAY_KEY_ENV}) and "
            f"{THROWAWAY_CONFIRM_ENV}=yes, not run"
        )
    for tool in ("jobsctl", "agent-spawn", "claude-session", "ticket-queue", "ticketctl", "wtctl"):
        tool_path(tool)
    ran = run_tracked(
        [
            sys.executable,
            "-m",
            "ticket_work",
            "--json",
            "--config",
            config,
            "--yes",
            "--actor",
            "human:live-suite",
            "start",
            key,
        ],
        env={**real_env, "PYTHONPATH": os.pathsep.join(sys.path)},
        timeout=900,
    )
    evidence.add("pid", ran.pid)
    assert ran.code == 0, f"start exited {ran.code}"
    result = json.loads(ran.stdout)
    evidence.add("start_result_keys", sorted(result))
    assert isinstance(result, dict) and {"work", "claim", "job"} <= set(result)
