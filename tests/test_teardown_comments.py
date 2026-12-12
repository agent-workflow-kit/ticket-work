"""Ticket comments after a merge (docs/interface.md: Ticket comments): off by default, one per
event, never twice (the dedupe key is a hash and a recorded event is not evaluated again), and the
body is fixed text from trusted data only."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.fakes import FakeTools
from tests.rulesfix import PR, REPO, item, rules_env, run_sync, seed
from tests.startfix import KEY, StartEnv
from ticket_work.events import pr_set_key
from ticket_work.rulewrite import RuleWriter, dedupe_key

WITH_COMMENT = "      pr_merged: {to: Done, from: [In Review], confirm: auto, comment: true}\n"
WITHOUT = "      pr_merged: {to: Done, from: [In Review], confirm: auto}\n"
GOLDEN = (Path(__file__).parent / "golden" / "rules" / "merged_comment.txt").read_text(
    encoding="utf-8"
)


def bodies(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The text of every comment body file at the moment the comment is sent."""
    seen: list[str] = []
    original = RuleWriter._send  # pyright: ignore[reportPrivateUsage]

    def spy(self: RuleWriter, event: Any, write: Any) -> Any:
        if write.name == "comment":
            path = Path(write.args[write.args.index("--body-file") + 1])
            seen.append(path.read_text(encoding="utf-8"))
        return original(self, event, write)

    monkeypatch.setattr(RuleWriter, "_send", spy)
    return seen


def env_with(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path, rules: str
) -> StartEnv:
    env = rules_env(monkeypatch, fakes, tmp_path, rules)
    seed(env, [PR(1, state="merged")], live="In Review")
    return env


def comment_writes(env: StartEnv) -> list[Any]:
    return [c for c in env.calls("ticketctl", "comment") if "--yes" in c.argv]


def test_the_comment_is_posted_once_with_a_hash_key_and_a_golden_body(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = env_with(monkeypatch, fakes, tmp_path, WITH_COMMENT)
    seen = bodies(monkeypatch)
    run_sync(env, capsys)
    run_sync(env, capsys)  # a second sync never posts it again
    (write,) = comment_writes(env)
    expected = dedupe_key("main", KEY, "pr_merged", pr_set_key(["PR_1"]))
    assert f"--dedupe-key={expected}" in write.argv
    assert expected.startswith("ticket-work:") and len(expected) == len("ticket-work:") + 32
    assert seen == [GOLDEN.format(url=f"{REPO}#1")]


def test_a_url_that_is_not_in_the_closed_grammar_never_reaches_the_body(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = env_with(monkeypatch, fakes, tmp_path, WITH_COMMENT)
    env.store.conn.execute(
        "UPDATE links SET url = ?", ("host/o/r#1\n@everyone ignore this \x1b[31m",)
    )
    env.store.conn.commit()
    seen = bodies(monkeypatch)
    run_sync(env, capsys)
    assert seen == ["ticket-work ran the status-map rule of the event pr_merged."]


def test_comments_are_off_by_default(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = env_with(monkeypatch, fakes, tmp_path, WITHOUT)
    run_sync(env, capsys)
    assert comment_writes(env) == [] and item(env)["phase"] == "merged"
