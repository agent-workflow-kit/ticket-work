"""``agent_failed`` for no pull request after ``done`` needs the linking result (PR linking)."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests import test_sync_review
from tests.jobfix import agent_result, run_entry, show_doc, write_artifact
from tests.startfix import WORK_ID, StartEnv
from tests.storefix import add_link
from tests.test_sync import attention, run_sync, with_agent

env = test_sync_review.env  # the fixture of the sync review tests


def done_agent(env: StartEnv, tmp_path: Path) -> None:
    outcome = agent_result("done", 0, artifact=write_artifact(tmp_path))["run"]
    done = show_doc(
        attention=None, park_reason="done", csession_id="cs-abcdefgh", runs=[run_entry(outcome)]
    )
    done["agent"]["last_outcome"] = "done"
    with_agent(env, done)


def test_no_pull_request_after_done_sets_agent_failed_until_one_is_linked(
    env: StartEnv,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    done_agent(env, tmp_path)
    run_sync(env, capsys)
    assert attention(env)["agent_failed"] == {"code": "no_pr"}
    add_link(
        env.store, WORK_ID, "p1", state="candidate", counts=0
    )  # a candidate is no pull request
    env.store.conn.commit()
    run_sync(env, capsys)
    assert attention(env)["agent_failed"] == {"code": "no_pr"}
    env.store.conn.execute("DELETE FROM links WHERE pr_id = 'p1'")  # sync dropped the stale one
    add_link(env.store, WORK_ID, "p1", state="linked")
    env.store.conn.commit()
    run_sync(env, capsys)
    assert "agent_failed" not in attention(env)


def test_an_ignored_link_is_no_pull_request(
    env: StartEnv,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    done_agent(env, tmp_path)
    add_link(env.store, WORK_ID, "p1", state="ignored", counts=0)
    env.store.conn.commit()
    run_sync(env, capsys)
    assert attention(env)["agent_failed"] == {"code": "no_pr"}
