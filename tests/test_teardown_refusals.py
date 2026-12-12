"""Teardown refusals and retries, and crash windows, as process-level tests (docs/interface.md:
Teardown): every refusal is recorded, retried at every sync and fires ``post-attention`` once; a
sync killed anywhere is finished by a later one without a second destructive call."""

from __future__ import annotations

import signal
from pathlib import Path

import pytest

from tests.claimfix import listing
from tests.fakes import FakeTools
from tests.rulesfix import item, quiet, record_posts, run_sync, sync_child, table
from tests.startfix import StartEnv
from tests.teardownfix import (
    attention_of,
    hooks_of,
    merged_env,
    prime,
    refuse,
    releases,
    state_of,
    teardowns,
    tombstone,
)

REFUSALS = [
    "dirty",
    "unpushed",
    "in_use",
    "repo_config_changed",
    "held",
    "live",
    "locked",
    "unlinked",
    "tearing_down",
]


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    return merged_env(monkeypatch, fakes, tmp_path)


def again(env: StartEnv) -> None:
    """The fakes of the next run: nothing injected, the usual quiet answers."""
    env.fakes.reset_rules()
    quiet(env, live="Done")
    prime(env)


@pytest.mark.parametrize("reason", REFUSALS)
def test_a_refusal_is_recorded_kept_and_retried_until_it_succeeds(
    env: StartEnv,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
) -> None:
    posts = record_posts(monkeypatch)
    refuse(env, reason)
    code, _, _ = run_sync(env, capsys)
    assert code == 0  # a refusal is the item's state, not a failure of the run
    assert state_of(env) == ("refused", "held")  # the claim is kept
    assert attention_of(env)["teardown_refused"] == {"code": reason}
    assert releases(env) == []
    assert all("--force" not in c.argv for c in teardowns(env))
    run_sync(env, capsys)  # the same refusal again: the attention is not set a second time
    assert len(teardowns(env)) == 2
    assert [p["reason"] for p in hooks_of(posts) if p["reason"] == "teardown_refused"] == [
        "teardown_refused"
    ]
    again(env)
    run_sync(env, capsys)
    assert state_of(env) == ("done", "released")
    assert "teardown_refused" not in attention_of(env)
    assert len(releases(env)) == 1


def test_a_held_refusal_names_the_holder_agents(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    refuse(
        env,
        "held",
        lower_error={
            "holders": ["ag-cccccccc", "not an id", "ag-bbbbbbbb"],
            "x": {"holders": []},
            "others": ["ag-dddddddd"],  # a list under another key is not a holder list
        },
    )
    run_sync(env, capsys)
    assert attention_of(env)["teardown_refused"] == {
        "code": "held",
        "holders": ["ag-bbbbbbbb", "ag-cccccccc"],
    }


def test_a_hook_veto_and_an_escalation_are_refusals(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fakes.fail_error("agent-spawn", 11, "vetoed", command="teardown", first=True)
    run_sync(env, capsys)
    assert attention_of(env)["teardown_refused"] == {"code": "vetoed"}
    again(env)
    env.fakes.fail_error("agent-spawn", 13, "escalated", command="teardown", first=True)
    run_sync(env, capsys)
    assert attention_of(env)["teardown_refused"] == {"code": "escalated"}
    assert state_of(env) == ("refused", "held")


def test_a_partial_teardown_is_a_refusal_and_is_continued(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fakes.fail_error("agent-spawn", 12, "partial", command="teardown", first=True)
    run_sync(env, capsys)
    assert attention_of(env)["teardown_refused"] == {"code": "partial"}
    again(env)
    run_sync(env, capsys)
    assert state_of(env) == ("done", "released")


def test_a_transient_failure_leaves_everything_as_it_was(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    env.fakes.fail_exit("agent-spawn", 12, "teardown", first=True)
    code, out, _ = run_sync(env, capsys)
    assert code == 12 and any(e["step"] == "cleanup" for e in out["errors"])
    assert state_of(env) == ("pending", "held") and releases(env) == []
    again(env)
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and state_of(env) == ("done", "released")


def test_stop_clears_a_refusal_and_releases_the_claim_but_keeps_the_teardown_state(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    from ticket_work.cli import main

    refuse(env, "dirty")
    run_sync(env, capsys)
    assert main(env.args("stop", "DEMO-2")) == 0
    capsys.readouterr()
    assert "teardown_refused" not in attention_of(env)
    assert state_of(env) == ("refused", "released")


# --- crash windows ------------------------------------------------------------------------------

WINDOWS = [
    ("before-show", "before", "agent-spawn", "show", False),
    ("before-teardown", "before", "agent-spawn", "teardown", False),
    ("after-teardown", "after", "agent-spawn", "teardown", True),
    ("before-release", "before", "ticket-queue", "release", True),
    ("after-release", "after", "ticket-queue", "release", True),
]


@pytest.mark.parametrize(
    ("when", "tool", "command", "gone"),
    [w[1:] for w in WINDOWS],
    ids=[w[0] for w in WINDOWS],
)
def test_a_sync_killed_anywhere_is_finished_by_the_next_without_a_second_teardown(
    env: StartEnv, when: str, tool: str, command: str, gone: bool
) -> None:
    env.fakes.crash(when, tool, command, first=True)
    proc = sync_child(env)
    assert proc.returncode == -signal.SIGKILL, (proc.returncode, proc.stderr[-400:])
    landed = len([c for c in teardowns(env) if c.exit is not None])
    again(env)
    if gone or landed:
        tombstone(env)  # the teardown landed: the agent is a tombstone
    proc = sync_child(env)
    assert proc.returncode == 0, (proc.stdout[-500:], proc.stderr[-500:])
    assert state_of(env) == ("done", "released")
    assert len([c for c in teardowns(env) if c.exit is not None]) - landed <= (0 if gone else 1)
    settled = (table(env, "work_items"), table(env, "events"))
    seen = (len(teardowns(env)), len(releases(env)))
    # the claim is gone at ticket-queue now (the fakes keep no state)
    env.fakes.respond("ticket-queue", "claims", payload=listing(), first=True)
    proc = sync_child(env)
    assert proc.returncode == 0, proc.stderr[-400:]
    after = (table(env, "work_items"), table(env, "events"))
    assert after == settled
    assert table(env, "outbox") == []
    assert (len(teardowns(env)), len(releases(env))) == seen  # nothing is done a third time
    assert item(env)["cleanup_claim"] == "released"
