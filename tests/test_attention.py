"""The attention set: closed reasons, details, pure rules (docs/interface.md, Attention reasons)."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ticket_work import attention as at
from ticket_work.attention import AttentionError, Hold, PrView, Trigger
from ticket_work.events import AgentFacts, Event
from ticket_work.exits import Attention
from ticket_work.scope import ACTIVE
from ticket_work.statusmap import Evaluation, StoredEvent

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 1, 20, tzinfo=UTC)


def test_reasons_equal_the_schema_enum() -> None:
    defs = json.loads((ROOT / "schemas" / "defs.json").read_text())
    assert list(at.REASONS) == defs["$defs"]["attention_reason"]["enum"]


def test_interface_table_lists_exactly_the_reasons() -> None:
    text = (ROOT / "docs" / "interface.md").read_text()
    table = text.split("### Attention reasons")[1].split("### Phase scope")[0]
    assert re.findall(r"^\| `(\w+)` \|", table, re.M) == list(at.REASONS)


@pytest.mark.parametrize("bad", ["", "nope", "PR_IDLE", None, 3, "pr_idle "])
def test_unknown_reason_is_refused(bad: object) -> None:
    with pytest.raises(AttentionError):
        at.check_reason(bad)
    with pytest.raises(AttentionError):
        at.clean_detail(bad, None)  # type: ignore[arg-type]


# --- details ------------------------------------------------------------------------------------


def test_detail_none_and_string_code() -> None:
    assert at.clean_detail("job_failed", None) is None
    assert at.clean_detail("job_failed", "job_missing") == {"code": "job_missing"}
    assert at.from_exit_attention(Attention("agent_missing")) == ("agent_missing", None)
    assert at.from_exit_attention(Attention("job_failed", "job_missing")) == (
        "job_failed",
        {"code": "job_missing"},
    )


def test_hostile_text_is_sanitized_and_bounded() -> None:
    out = at.clean_detail("job_failed", {"code": "a\x1b[31m‮b\nc" + "x" * 5000})
    assert out is not None
    code = out["code"]
    assert len(code) <= at.TEXT_LIMIT
    assert all(ord(c) >= 32 and ord(c) != 127 for c in code)
    assert "‮" not in code and "<U+001B>" in code


@pytest.mark.parametrize(
    ("reason", "detail"),
    [
        ("job_failed", {"code": "x", "extra": "y"}),  # unknown key
        ("job_failed", {"code": 5}),  # not a string
        ("job_failed", {"code": ""}),  # empty
        ("job_failed", ["x"]),  # not an object
        ("job_failed", 7),
        ("rule_failed", None),  # required
        ("rule_failed", "from_mismatch"),  # string only where a code exists
        ("rule_failed", {"event": "pr_merged"}),  # reason missing
        ("rule_failed", {"event": "bogus", "reason": "x"}),  # event outside the closed set
        ("restore_failed", {"code": "made_up"}),
        ("restore_failed", None),
        ("candidate_link", {"pr_ids": []}),
        ("candidate_link", {"pr_ids": "pr#1"}),
        ("candidate_link", {"pr_ids": ["x"] * 3 + [str(i) for i in range(at.MAX_IDS)]}),
        ("candidate_link", {"pr_ids": [1]}),
        ("agent_failed", {"__proto__": "x"}),
        (
            "sync_failed",
            {"step": "agents", "code": "x", "more": 1},
        ),
    ],
)
def test_bad_details_are_refused(reason: str, detail: object) -> None:
    with pytest.raises(AttentionError):
        at.clean_detail(reason, detail)


def test_detail_shapes() -> None:
    assert at.clean_detail("rule_failed", {"reason": "vetoed", "event": "pr_merged"}) == {
        "event": "pr_merged",
        "reason": "vetoed",
    }
    assert at.clean_detail("candidate_link", {"pr_ids": ["b", "a", "b"]}) == {"pr_ids": ["a", "b"]}
    for code in at.RESTORE_FAILED_CODES:
        assert at.clean_detail("restore_failed", code) == {"code": code}
    assert at.clean_detail("sync_failed", {"code": "lease_held_long"}) == {
        "code": "lease_held_long"
    }
    assert at.clean_detail("sync_failed", {}) is None


# --- pull request rules -------------------------------------------------------------------------


def pr(pr_id: str, state: str = "open", **kw: object) -> PrView:
    return PrView(pr_id, state, **kw)  # type: ignore[arg-type]


def test_pr_idle() -> None:
    old = NOW - timedelta(days=15)
    new = NOW - timedelta(days=1)
    idle = timedelta(days=14)
    assert at.pr_idle([pr("a", activity_at=old)], NOW, idle) == Hold()
    assert at.pr_idle([pr("a", activity_at=old), pr("b", activity_at=new)], NOW, idle) is None
    assert at.pr_idle([pr("a", "closed", activity_at=old)], NOW, idle) is None  # none open
    assert at.pr_idle([pr("a", activity_at=old, counts=False)], NOW, idle) is None
    assert at.pr_idle([pr("a")], NOW, idle) is None  # unknown activity never alarms
    assert at.pr_idle([pr("a", activity_at=NOW - idle)], NOW, idle) == Hold()  # boundary


def test_pr_closed_unmerged() -> None:
    assert at.pr_closed_unmerged([pr("a", "closed"), pr("b", "closed")]) == Hold()
    assert at.pr_closed_unmerged([pr("a", "closed"), pr("b", "open")]) is None
    assert at.pr_closed_unmerged([pr("a", "closed"), pr("b", "merged")]) is None
    assert at.pr_closed_unmerged([]) is None
    assert at.pr_closed_unmerged([pr("a", "closed", counts=False)]) is None


def test_superseded_pairs() -> None:
    def p(i: str, state: str, created: str, base: str = "main", repo: str = "r") -> PrView:
        return pr(i, state, created=created, base_ref=base, repo=repo)

    assert at.superseded([p("a", "open", "t1"), p("b", "open", "t2")]) == Hold({"pr_ids": ["a"]})
    assert at.superseded([p("a", "closed", "t1"), p("b", "merged", "t2")]) == Hold(
        {"pr_ids": ["a"]}
    )
    assert at.superseded([p("a", "merged", "t1"), p("b", "open", "t2")]) is None  # older merged
    assert at.superseded([p("a", "open", "t1"), p("b", "open", "t2", base="dev")]) is None
    assert at.superseded([p("a", "open", "t1"), p("b", "open", "t2", repo="s")]) is None
    assert at.superseded([p("a", "open", "t1"), p("b", "open", "t1")]) is None  # tie
    assert at.superseded([pr("a"), pr("b")]) is None  # nothing known
    assert at.superseded([p("a", "open", "t1"), p("b", "open", "t2")][::-1]) == Hold(
        {"pr_ids": ["a"]}
    )


def test_candidate_link() -> None:
    assert at.candidate_link([]) is None
    assert at.candidate_link(["b", "a", "a"]) == Hold({"pr_ids": ["a", "b"]})


# --- agent and job rules ------------------------------------------------------------------------


def test_agent_blocked() -> None:
    assert at.agent_blocked(AgentFacts(attention="blocked")) == Hold({"code": "blocked"})
    assert at.agent_blocked(AgentFacts(attention="escalated")) == Hold({"code": "escalated"})
    assert at.agent_blocked(AgentFacts(attention="blocked", live=True)) is None
    assert at.agent_blocked(AgentFacts(attention="blocked", last_outcome="done")) is None
    assert at.agent_blocked(AgentFacts(attention="failed")) is None
    assert at.agent_blocked(AgentFacts()) is None


@pytest.mark.parametrize("code", ["failed", "timeout", "lost", "unreported"])
def test_agent_failed_by_attention(code: str) -> None:
    assert at.agent_failed(AgentFacts(attention=code), "working") == Hold({"code": code})


def test_agent_failed_other_causes_and_clears() -> None:
    launch = AgentFacts(attention="launch_failed")
    assert at.agent_failed(launch, "working") == Hold({"code": "launch_failed"})
    assert at.agent_failed(launch, "in_review") == Hold({"code": "launch_failed"})
    assert at.agent_failed(launch, "starting") is None
    bad = AgentFacts(artifact_problem=True, last_outcome="done")
    assert at.agent_failed(bad, "working") == Hold({"code": "artifact_invalid"})
    assert at.agent_failed(bad, "working", artifact_code="artifact_missing") == Hold(
        {"code": "artifact_missing"}
    )
    with pytest.raises(AttentionError):
        at.agent_failed(bad, "working", artifact_code="other")
    nopr = AgentFacts(last_outcome="done", artifact_valid=False)
    assert at.agent_failed(nopr, "working", no_pr_after_done=True) == Hold(
        {"code": "no_pull_request"}
    )
    assert at.agent_failed(nopr, "working") is None
    # a later run that is live, or done with a valid artifact, clears it
    assert at.agent_failed(AgentFacts(attention="failed", live=True), "working") is None
    ok = AgentFacts(attention="failed", last_outcome="done", artifact_valid=True)
    assert at.agent_failed(ok, "working", no_pr_after_done=True) is None


def test_job_held() -> None:
    assert at.job_held(True, False, "launch_escalated") == Hold({"code": "launch_escalated"})
    assert at.job_held(True, False) == Hold(None)
    assert at.job_held(True, True) is None  # the agent reported: agent_blocked owns it
    assert at.job_held(False, False) is None


# --- rule_failed: the Evaluation / StoredEvent seam ----------------------------------------------


def test_rule_failed_from_evaluation() -> None:
    merged = Event("pr_merged", "k")
    assert at.rule_failed_from_evaluation(Evaluation(merged, None, "from_mismatch")) == Hold(
        {"event": "pr_merged", "reason": "from_mismatch"}
    )
    assert at.rule_failed_from_evaluation(Evaluation(merged, None, None)) is None
    assert at.rule_failed_from_evaluation(Evaluation(merged, None, "no_rule")) is None
    other = Evaluation(Event("pr_ready", "once"), None, "from_mismatch")
    assert at.rule_failed_from_evaluation(other) is None  # skipped only fires post-status


def test_rule_failed_from_recorded_outcomes() -> None:
    S = StoredEvent
    assert at.rule_failed({}) is None
    assert at.rule_failed({"pr_opened": S("failed", "rejected")}) == Hold(
        {"event": "pr_opened", "reason": "rejected"}
    )
    assert at.rule_failed({"started": S("failed")}) == Hold(
        {"event": "started", "reason": "failed"}
    )
    assert at.rule_failed({"pr_merged": S("skipped", "vetoed")}) == Hold(
        {"event": "pr_merged", "reason": "vetoed"}
    )
    # a skip of another event only fires post-status
    assert at.rule_failed({"pr_ready": S("skipped", "from_mismatch")}) is None
    # re-evaluated to applied, declined or a final skip: no longer holds
    for done in (S("applied"), S("declined"), S("skipped", "no_rule"), S("skipped", "caught_up")):
        assert at.rule_failed({"pr_merged": done}) is None
    # deterministic: the first event in canonical order names the detail
    both = {"stopped": S("failed", "x"), "pr_opened": S("failed", "y")}
    assert at.rule_failed(both) == Hold({"event": "pr_opened", "reason": "y"})


# --- clear table --------------------------------------------------------------------------------


def test_active_only_reasons_use_scope_active() -> None:
    for phase in ("pending", "applying", "starting", "working", "in_review", "merged", "stopped"):
        assert at.allowed_in_phase("ticket_diverged", phase) == (phase in ACTIVE)
        assert at.allowed_in_phase("claim_lost", phase) == (phase in ACTIVE)
        assert at.allowed_in_phase("pr_idle", phase)


@pytest.mark.parametrize(
    ("trigger", "reasons"),
    [
        (Trigger.RESTART, ["restore_failed", "pending_expired"]),
        (
            Trigger.STOP,
            [
                "restore_failed",
                "pr_closed_unmerged",
                "job_failed",
                "pending_expired",
                "sprint_failed",
                "rule_failed",
            ],
        ),
        (Trigger.JOB_ADDED, ["job_failed"]),
        (Trigger.SYNC_OK, ["sync_failed"]),
        (Trigger.TEARDOWN_DONE, ["teardown_refused"]),
        (Trigger.MERGED, ["sprint_failed"]),
        (Trigger.CLAIM_HELD, ["claim_lost"]),
        (Trigger.AGENT_FOUND, ["agent_missing"]),
        (Trigger.LEFT_ACTIVE, ["ticket_diverged", "claim_lost"]),
    ],
)
def test_clear_table(trigger: Trigger, reasons: list[str]) -> None:
    assert list(at.cleared_by(trigger)) == reasons


def test_every_reason_has_a_way_to_clear() -> None:
    derived = {
        "pr_idle",
        "superseded",
        "candidate_link",
        "agent_blocked",
        "agent_failed",
        "job_held",
        "pr_closed_unmerged",
        "rule_failed",
    }
    triggered = {r for rs in at.CLEARS_ON.values() for r in rs}
    assert set(at.REASONS) <= derived | triggered
