"""Review round 2 of the sync Rules step (docs/interface.md: Events, Confirmation matrix, Pending
confirmations): a superseded event still widens the ``from`` chain, a human refusal does not, the
claim renewal is skipped when no claim is held, a merged item keeps the failures that hold, and an
exception while settling the dialog leaves no comment body file behind.

Every test gets the fakes of ``tests.fakes`` (an explicit ``PATH`` of fake tools), never a real
program."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.confirmfix import person
from tests.fakes import FakeTools
from tests.pendfix import reject
from tests.rulesfix import (
    MERGED,
    PR,
    agent_answer,
    attention,
    item,
    outcomes,
    rules_env,
    run_sync,
    seed,
    set_live,
    sync_api,
    table,
    writes,
)
from tests.startfix import WORK_ID, StartEnv
from ticket_work import rulestep, workstore
from ticket_work.rulewrite import RuleWriter

ASK_OPENED = "      pr_opened: {to: In Review, from: [In Progress], confirm: ask}\n"
ASK_MERGED = "      pr_merged: {to: Done, from: [In Review], confirm: ask}\n"
ASK_BOTH = ASK_OPENED + ASK_MERGED


def records(env: StartEnv) -> list[dict[str, object]]:
    return [r for r in table(env, "pending") if r["action"] in ("transition", "comment")]


def merge_the_pr(env: StartEnv) -> None:
    env.store.conn.execute("UPDATE links SET facts = ?", (PR(1, state="merged").facts(),))
    env.store.conn.commit()


# --- R2-1: a superseded event widens the chain, a refused one does not ----------------------------


def test_a_superseded_event_still_widens_the_chain_of_the_retry(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Opened (pending), then merged (pending, which supersedes the opened record): when the merge
    record expires the retry builds the chain through the superseded ``pr_opened`` rule, and the
    ticket that never left In Progress is not a ``from_mismatch`` nobody refused."""
    env = rules_env(monkeypatch, fakes, tmp_path, ASK_BOTH)
    seed(env, [PR(1)], live="In Progress")
    run_sync(env, capsys)
    merge_the_pr(env)
    run_sync(env, capsys)
    assert outcomes(env)["pr_opened"] == ("declined", "superseded")
    assert item(env)["phase"] == "merged"
    env.store.conn.execute("UPDATE pending SET expires = '2026-12-07T11:00:00Z'")
    env.store.conn.commit()
    code, out, _ = run_sync(env, capsys)
    assert code == 0, out
    assert outcomes(env)["pr_merged"] == ("pending", None)
    (new,) = [r for r in records(env) if r["event"] == "pr_merged" and r["status"] == "open"]
    assert json.loads(str(new["details"]))["from_chain"] == ["In Review", "In Progress"]
    assert writes(env) == []


def test_a_refused_event_does_not_widen_the_chain_of_the_later_one(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A person rejected the ``pr_opened`` record: the later ``pr_merged`` must not fire from the
    status the refusal kept."""
    env = rules_env(monkeypatch, fakes, tmp_path, ASK_BOTH)
    seed(env, [PR(1)], live="In Progress")
    run_sync(env, capsys)
    (opened,) = records(env)
    code, done = reject(env, capsys, str(opened["id"]))
    assert code == 0, done
    assert outcomes(env)["pr_opened"] == ("declined", None)
    merge_the_pr(env)
    set_live(env, "In Progress")
    code, out, _ = run_sync(env, capsys)
    assert code == 0, out
    assert outcomes(env)["pr_merged"] == ("skipped", "from_mismatch")
    assert writes(env) == []


# --- R2-2: no renewal when no claim is held -------------------------------------------------------


@pytest.mark.parametrize("claim", ["released", "not_needed"])
def test_a_yes_renews_nothing_when_the_item_holds_no_claim(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path, claim: str
) -> None:
    renewed: list[str] = []

    def renew(svc: object, lease: object, cand: object) -> None:
        renewed.append("renew")

    monkeypatch.setattr(rulestep, "renew_claim", renew)
    env = rules_env(monkeypatch, fakes, tmp_path, ASK_OPENED)
    seed(env, [PR(1)], cleanup_claim=claim)
    with person([b"y\n"]) as terminal:
        output = sync_api(env, terminal.path)
    assert output.exit_code == 0, output.data
    assert renewed == []
    assert len(writes(env)) == 1
    assert outcomes(env)["pr_opened"] == ("applied", None)


# --- R2-3: rule_failed of a merged item over every recorded event ---------------------------------


def test_a_permanent_failure_of_pr_opened_holds_when_the_item_merges_in_the_same_sync(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The merge has no rule that acts, so the opened one is applied and fails for good while the
    item becomes ``merged`` in the same run: the failure still holds ``rule_failed``."""
    rules = (
        "      pr_opened: {to: In Review, from: [In Progress], confirm: auto}\n"
        "      pr_merged: {to: Done, from: [In Review], confirm: never}\n"
    )
    env = rules_env(monkeypatch, fakes, tmp_path, rules)
    seed(env, [PR(1, state="merged")], live="In Progress")
    env.fakes.fail_error(
        "ticketctl",
        20,
        "refused",
        command="transition",
        argv_has=("--yes",),
        reason="forbidden",
        validate=False,
        first=True,
    )
    code, out, _ = run_sync(env, capsys)
    assert code == 0, out
    assert item(env)["phase"] == "merged"
    assert outcomes(env)["pr_opened"] == ("failed", "forbidden")
    assert attention(env)["rule_failed"] == {"event": "pr_opened", "reason": "forbidden"}


def test_a_permanent_failure_of_an_agent_event_holds_when_the_item_merges(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = rules_env(monkeypatch, fakes, tmp_path, MERGED)
    seed(env, [PR(1, state="merged")], live="Done")
    with env.store.transaction() as conn:
        workstore.set_event(
            conn,
            WORK_ID,
            "agent_failed",
            "ag-1:1",
            outcome="failed",
            reason="forbidden",
            rule="agent_failed",
            seen_status="In Progress",
        )
    code, out, _ = run_sync(env, capsys)
    assert code == 0, out
    assert item(env)["phase"] == "merged"
    assert attention(env)["rule_failed"] == {"event": "agent_failed", "reason": "forbidden"}


# --- R2-4: an exception while settling leaves no body file ----------------------------------------


def test_an_exception_on_one_plan_abandons_the_plans_after_it(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    rules = (
        "      pr_opened: {to: In Review, from: [In Progress], confirm: ask, comment: true}\n"
        "      agent_blocked: {to: Blocked, confirm: ask, comment: true}\n"
    )
    env = rules_env(monkeypatch, fakes, tmp_path, rules)
    seed(env, [PR(1)], phase="working", live="In Progress", outcome=None)
    agent_answer(env, outcome=None, attention="blocked", run=2)
    abandoned: list[str] = []
    original_abandon = RuleWriter.abandon
    original_finish = RuleWriter.finish
    calls: list[str] = []

    def finish(self: RuleWriter, deferred: Any) -> Any:
        calls.append(deferred.event.name)
        result = original_finish(self, deferred)
        if len(calls) == 1:
            raise RuntimeError("the first plan broke")
        return result

    def abandon(self: RuleWriter, deferred: Any) -> Any:
        abandoned.append(deferred.event.name)
        return original_abandon(self, deferred)

    monkeypatch.setattr(RuleWriter, "finish", finish)
    monkeypatch.setattr(RuleWriter, "abandon", abandon)
    with person([b"y\n"]) as terminal:
        output = sync_api(env, terminal.path)  # the item's failure is isolated and reported
    assert [e["code"] for e in output.data["errors"]] == ["internal"], output.data
    assert len(abandoned) == 1 and abandoned[0] != calls[0]
    assert list((env.state_dir / "prompts").glob("*")) == []
