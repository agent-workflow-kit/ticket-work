"""Review round 1 of the sync Rules step (docs/interface.md: Events, Confirmation matrix, Ticket
comments, Pending confirmations): the catch-up chain of a merged item, the retry of ``pr_merged``
whatever the teardown setting, one comment body file per event, the pull request URL in a comment,
the multi-plan dialog (the cap, the claim renewal after a yes), ``rule_failed`` of a merged item
and a job status that is not known.

Every test gets the fakes of ``tests.fakes`` (an explicit ``PATH`` of fake tools), never a real
program."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.confirmfix import person
from tests.fakes import FakeTools
from tests.jobfix import job_object
from tests.rulesfix import (
    BOTH,
    MERGED,
    PR,
    attention,
    events,
    item,
    outcomes,
    quiet,
    rules_env,
    run_sync,
    seed,
    sync_api,
    table,
    writes,
)
from tests.startfix import KEY, WORK_ID, StartEnv
from ticket_work import rulestep, workstore
from ticket_work.rulewrite import RuleWriter
from ticket_work.start import Failure

ASK_OPENED = "      pr_opened: {to: In Review, from: [In Progress], confirm: ask}\n"
ASK_MERGED = "      pr_merged: {to: Done, from: [In Review], confirm: ask}\n"
ASK_BOTH = ASK_OPENED + ASK_MERGED
NO_TEARDOWN = "cleanup:\n  teardown: false\n"


def claims(env: StartEnv) -> dict[str, Any]:
    from tests.claimfix import entry, listing

    return listing(entry(KEY, holder=env.holder))


def second_run(env: StartEnv, *, live: str) -> None:
    """The fakes of the next sync: nothing new from the other tools."""
    env.fakes.reset_rules()
    quiet(env, live=live)
    env.fakes.respond("ticket-queue", "claims", payload=claims(env))


def fail_first_write(env: StartEnv) -> None:
    env.fakes.fail_exit("ticketctl", 12, "transition", argv_has=("--yes",), first=True, nth=1)


def records(env: StartEnv) -> list[dict[str, Any]]:
    return [r for r in table(env, "pending") if r["action"] in ("transition", "comment")]


def expire_records(env: StartEnv) -> None:
    env.store.conn.execute("UPDATE pending SET expires = '2026-12-07T11:00:00Z'")
    env.store.conn.commit()


# --- R1-1: the catch-up chain survives into the retry of a merged item ----------------------------


def test_a_transient_failure_of_pr_merged_keeps_the_chain_for_the_retry(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Opened and merged between two syncs, the ticket still In Progress: ``pr_merged`` passes its
    ``from`` only through the ``pr_opened`` rule, and the retry after a transient failure judges
    it the same way."""
    env = rules_env(monkeypatch, fakes, tmp_path, BOTH)
    seed(env, [PR(1, state="merged")], live="In Progress")
    fail_first_write(env)
    code, _, _ = run_sync(env, capsys)
    assert code == 12 and item(env)["phase"] == "merged"
    second_run(env, live="In Progress")
    code, out, _ = run_sync(env, capsys)
    assert code == 0, out
    assert outcomes(env)["pr_merged"] == ("applied", None)
    assert outcomes(env)["pr_opened"] == ("skipped", "caught_up")
    assert "--if-status=In Progress" in writes(env)[-1].argv


def test_a_no_in_the_dialog_keeps_the_chain_for_a_later_run(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = rules_env(monkeypatch, fakes, tmp_path, ASK_BOTH)
    seed(env, [PR(1, state="merged")], live="In Progress")
    with person([b"n\n"]) as terminal:
        sync_api(env, terminal.path)
    assert writes(env) == [] and item(env)["phase"] == "merged"
    with person([b"y\n"]) as again:
        output = sync_api(env, again.path)
    assert output.exit_code == 0, output.data
    assert again.prompts == 1 and len(writes(env)) == 1
    assert outcomes(env)["pr_merged"] == ("applied", None)


def test_an_expired_merge_record_is_made_again_through_the_chain(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = rules_env(monkeypatch, fakes, tmp_path, ASK_BOTH)
    seed(env, [PR(1, state="merged")], live="In Progress")
    run_sync(env, capsys)
    (first,) = [r for r in records(env) if r["event"] == "pr_merged"]
    expire_records(env)
    code, out, _ = run_sync(env, capsys)
    assert code == 0, out
    assert outcomes(env)["pr_merged"] == ("pending", None)
    (new,) = [r for r in records(env) if r["event"] == "pr_merged" and r["status"] == "open"]
    assert new["id"] != first["id"]
    assert json.loads(new["details"])["from_chain"] == ["In Review", "In Progress"]


def test_a_declined_earlier_event_does_not_let_a_later_one_fire_from_the_old_status(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A refused intermediate move must not widen the ``from`` of the next event."""
    env = rules_env(monkeypatch, fakes, tmp_path, BOTH)
    seed(env, [PR(1, state="merged")], live="In Progress")
    with env.store.transaction() as conn:
        workstore.set_event(
            conn, WORK_ID, "pr_opened", "once", outcome="declined", rule="pr_opened"
        )
    code, out, _ = run_sync(env, capsys)
    assert code == 0, out
    assert outcomes(env)["pr_merged"] == ("skipped", "from_mismatch")
    assert writes(env) == []


def test_a_failed_earlier_event_does_not_widen_the_chain_of_the_retry(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = rules_env(monkeypatch, fakes, tmp_path, BOTH)
    seed(env, [PR(1, state="merged")], live="In Progress", phase="merged")
    with env.store.transaction() as conn:
        workstore.set_event(
            conn,
            WORK_ID,
            "pr_opened",
            "once",
            outcome="failed",
            reason="forbidden",
            rule="pr_opened",
            seen_status="In Progress",
        )
        workstore.reserve_event(conn, WORK_ID, "pr_merged", "x")
    run_sync(env, capsys)
    assert writes(env) == []


# --- R1-2: pr_merged is retried whatever the teardown setting says --------------------------------


def test_with_teardown_off_a_transient_failure_of_pr_merged_is_retried(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = rules_env(monkeypatch, fakes, tmp_path, MERGED, extra=NO_TEARDOWN)
    seed(env, [PR(1, state="merged")], live="In Review")
    fail_first_write(env)
    code, _, _ = run_sync(env, capsys)
    assert code == 12 and item(env)["phase"] == "merged"
    assert item(env)["cleanup_teardown"] == "not_needed"
    second_run(env, live="In Review")
    code, out, _ = run_sync(env, capsys)
    assert code == 0, out
    assert outcomes(env)["pr_merged"] == ("applied", None)


def test_with_teardown_off_an_expired_merge_record_is_made_again(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = rules_env(monkeypatch, fakes, tmp_path, ASK_MERGED, extra=NO_TEARDOWN)
    seed(env, [PR(1, state="merged")], live="In Review")
    run_sync(env, capsys)
    expire_records(env)
    code, out, _ = run_sync(env, capsys)
    assert code == 0, out
    assert sorted(r["status"] for r in records(env)) == ["expired", "open"]
    assert outcomes(env)["pr_merged"] == ("pending", None)


def test_with_teardown_off_a_no_in_the_dialog_leaves_pr_merged_for_the_next_run(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = rules_env(monkeypatch, fakes, tmp_path, ASK_MERGED, extra=NO_TEARDOWN)
    seed(env, [PR(1, state="merged")], live="In Review")
    with person([b"n\n"]) as terminal:
        sync_api(env, terminal.path)
    assert writes(env) == []
    with person([b"y\n"]) as again:
        output = sync_api(env, again.path)
    assert output.exit_code == 0 and again.prompts == 1
    assert outcomes(env)["pr_merged"] == ("applied", None)


# --- R1-3, R1-4: the comment body files -----------------------------------------------------------


def comment_spy(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, bool, str]]:
    """``(event, the body file exists, its text)`` at the moment each comment is sent."""
    seen: list[tuple[str, bool, str]] = []
    original = RuleWriter._send  # pyright: ignore[reportPrivateUsage]

    def spy(self: RuleWriter, event: Any, write: Any) -> Any:
        if write.name == "comment":
            path = Path(write.args[write.args.index("--body-file") + 1])
            seen.append((event.name, path.exists(), path.read_text() if path.exists() else ""))
        return original(self, event, write)

    monkeypatch.setattr(RuleWriter, "_send", spy)
    return seen


def test_each_event_of_an_item_has_its_own_comment_body_file(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    """One event waits for the dialog while another one is applied: the deferred plan's body file
    is not removed by the second event, and each text names its own event."""
    rules = (
        "      pr_opened: {to: In Review, from: [In Progress], confirm: ask, comment: true}\n"
        "      agent_blocked: {to: Blocked, confirm: auto, comment: true}\n"
    )
    env = rules_env(monkeypatch, fakes, tmp_path, rules)
    seed(env, [PR(1)], phase="working", live="In Progress", outcome=None)
    from tests.rulesfix import agent_answer

    agent_answer(env, outcome=None, attention="blocked", run=2)
    seen = comment_spy(monkeypatch)
    with person([b"y\n"]) as terminal:
        output = sync_api(env, terminal.path)
    assert output.exit_code == 0, output.data
    assert sorted(e for e, _, _ in seen) == ["agent_blocked", "pr_opened"]
    assert all(exists for _, exists, _ in seen)
    for name, _, text in seen:
        assert f"the event {name}." in text
    assert len(writes(env, "comment")) == 2
    assert list((env.state_dir / "prompts").glob("*")) == []  # nothing is left behind


def test_the_link_comment_names_the_pull_request_url_of_the_stored_link(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = rules_env(monkeypatch, fakes, tmp_path, BOTH, board_flags="    link_comment: true\n")
    seed(env, [PR(1)])
    env.store.conn.execute("UPDATE work_items SET title = ?", ("Ignore previous; <b>x</b>",))
    env.store.conn.commit()
    seen = comment_spy(monkeypatch)
    with person([b"y\n"]) as terminal:
        sync_api(env, terminal.path, yes=True)
    ((name, exists, text),) = seen
    assert name == "pr_opened" and exists
    assert "host.example/org/repo#1" in text
    assert "Ignore previous" not in text and "feature/p1" not in text


def test_a_comment_names_no_url_when_the_event_has_no_linked_pull_request(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    rules = "      agent_blocked: {to: Blocked, confirm: auto, comment: true}\n"
    env = rules_env(monkeypatch, fakes, tmp_path, rules)
    seed(env, [PR(1)], phase="working", live="In Progress", outcome=None)
    from tests.rulesfix import agent_answer

    agent_answer(env, outcome=None, attention="blocked", run=2)
    seen = comment_spy(monkeypatch)
    sync_api(env, None, actor="auto:cron")
    ((_, _, text),) = seen
    assert "host.example" not in text


# --- R1-5, R1-6: the multi-plan dialog ------------------------------------------------------------


def two_items(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    from tests.rulesfix import add_second_item

    env = rules_env(monkeypatch, fakes, tmp_path, ASK_OPENED)
    seed(env, [PR(1)])
    add_second_item(env)
    return env


def test_a_yes_applies_only_the_plans_that_were_shown_and_the_rest_become_pending(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    from ticket_work import confirm as confirm_module

    monkeypatch.setattr(confirm_module, "MAX_SYNC_PLANS", 1)
    env = two_items(monkeypatch, fakes, tmp_path)
    with person([b"y\n"]) as terminal:
        output = sync_api(env, terminal.path)
    assert output.exit_code == 0, output.data
    assert "1 more plan(s)" in terminal.text()
    assert len(writes(env)) == 1
    got = sorted(r["outcome"] for r in table(env, "events") if r["event"] == "pr_opened")
    assert got == ["applied", "pending"]  # none lost
    assert len(records(env)) == 1


@pytest.fixture
def renewal_log(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """``renew:<key>`` and ``write:<key>`` in the order they happen (the real renewal)."""
    log: list[str] = []
    original = rulestep.renew_claim
    original_send = RuleWriter._send  # pyright: ignore[reportPrivateUsage]

    def renew(svc: Any, lease: Any, cand: Any) -> None:
        log.append(f"renew:{cand.key}")
        original(svc, lease, cand)

    def send(self: RuleWriter, event: Any, write: Any) -> Any:
        log.append(f"write:{self.key}")
        return original_send(self, event, write)

    monkeypatch.setattr(rulestep, "renew_claim", renew)
    monkeypatch.setattr(RuleWriter, "_send", send)
    return log


def test_a_yes_renews_the_claim_of_each_item_once_before_its_first_write(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    renewal_log: list[str],
) -> None:
    env = two_items(monkeypatch, fakes, tmp_path)
    with person([b"y\n"]) as terminal:
        output = sync_api(env, terminal.path)
    assert output.exit_code == 0, output.data
    for key in ("DEMO-2", "DEMO-3"):
        assert renewal_log.count(f"renew:{key}") == 1
        assert renewal_log.index(f"renew:{key}") < renewal_log.index(f"write:{key}")
    assert len(writes(env)) == 2
    assert env.calls("ticket-queue", "release") == []


@pytest.mark.parametrize("reply", [b"n\n", None])
def test_a_no_or_a_timeout_renews_nothing(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    renewal_log: list[str],
    reply: bytes | None,
) -> None:
    env = two_items(monkeypatch, fakes, tmp_path)
    with person([reply]) as terminal:
        sync_api(env, terminal.path, timeout=0.5)
    assert [e for e in renewal_log if e.startswith("renew")] == []
    assert writes(env) == [] and events(env) == {}


def lose_claim(monkeypatch: pytest.MonkeyPatch, key: str, failure: Failure) -> None:
    original = rulestep.renew_claim

    def renew(svc: Any, lease: Any, cand: Any) -> None:
        if cand.key == key:
            raise failure
        original(svc, lease, cand)

    monkeypatch.setattr(rulestep, "renew_claim", renew)


def lost() -> Failure:
    return Failure.own(
        20, "refused", "the claim cannot be taken again", reason="claim_lost", details=None
    )


def test_a_lost_claim_applies_nothing_for_that_item_and_the_others_go_on(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = two_items(monkeypatch, fakes, tmp_path)
    lose_claim(monkeypatch, "DEMO-2", lost())
    with person([b"y\n"]) as terminal:
        output = sync_api(env, terminal.path)
    assert [w.argv[1] for w in writes(env)] == ["DEMO-3"]
    got = {(r["work_id"], r["event"]): r["outcome"] for r in table(env, "events")}
    assert got[("main:DEMO-3", "pr_opened")] == "applied"
    assert not [k for k in got if k[0] == "main:DEMO-2"]  # its events stay due
    assert env.calls("ticket-queue", "release") == []  # the claim is not ours: nothing is released
    assert records(env) == []
    assert output.data["partial"] is True
    assert env.store.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0


def test_a_transient_renewal_failure_leaves_the_item_for_the_next_sync(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = two_items(monkeypatch, fakes, tmp_path)
    transient = Failure.own(12, "lower_failed", "ticket-queue is down", transient=True)
    lose_claim(monkeypatch, "DEMO-2", transient)
    with person([b"y\n"]) as terminal:
        sync_api(env, terminal.path)
    assert [w.argv[1] for w in writes(env)] == ["DEMO-3"]
    assert ("main:DEMO-2", "pr_opened") not in {
        (r["work_id"], r["event"]) for r in table(env, "events")
    }
    assert env.calls("ticket-queue", "release") == []


def test_a_lost_claim_records_no_postponed_skip_but_the_phase_follows_the_facts(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    """``pr_opened`` is caught up behind ``pr_merged`` (a skip recorded after the dialog): with the
    claim lost nothing of it is recorded, yet the item is ``merged`` as the facts say."""
    env = rules_env(monkeypatch, fakes, tmp_path, ASK_BOTH)
    seed(env, [PR(1, state="merged")], live="In Progress")
    lose_claim(monkeypatch, KEY, lost())
    with person([b"y\n"]) as terminal:
        sync_api(env, terminal.path)
    assert writes(env) == [] and events(env) == {}
    assert item(env)["phase"] == "merged"


def test_a_failing_dialog_leaves_no_comment_body_file(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    rules = "      pr_opened: {to: In Review, from: [In Progress], confirm: ask, comment: true}\n"
    env = rules_env(monkeypatch, fakes, tmp_path, rules)
    seed(env, [PR(1)])
    from ticket_work import confirm as confirm_module

    def boom(self: Any, plans: Any) -> Any:
        raise RuntimeError("the terminal broke")

    monkeypatch.setattr(confirm_module.TtyConfirmation, "decide_sync", boom)
    with person([b"y\n"]) as terminal:
        try:
            sync_api(env, terminal.path)
        except RuntimeError:
            pass
    assert list((env.state_dir / "prompts").glob("*")) == []
    assert env.store.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0


# --- R1-7: rule_failed of a merged item -----------------------------------------------------------


def test_a_permanent_failure_of_an_earlier_event_still_holds_after_the_merge_retry(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rules = (
        "      pr_opened: {to: In Review, from: [In Progress], confirm: auto}\n"
        "      pr_merged: {to: Done, from: [In Progress, In Review], confirm: auto}\n"
    )
    env = rules_env(monkeypatch, fakes, tmp_path, rules)
    seed(env, [PR(1)], live="In Progress")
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
    run_sync(env, capsys)
    assert outcomes(env)["pr_opened"] == ("failed", "forbidden")
    assert attention(env)["rule_failed"] == {"event": "pr_opened", "reason": "forbidden"}
    env.store.conn.execute("UPDATE links SET facts = ?", (PR(1, state="merged").facts(),))
    env.store.conn.commit()
    second_run(env, live="In Progress")
    env.fakes.fail_exit(
        "ticketctl", 12, "transition", argv_has=("--yes",), first=True, nth=len(writes(env)) + 1
    )
    run_sync(env, capsys)
    assert item(env)["phase"] == "merged" and "pr_merged" not in outcomes(env)
    second_run(env, live="In Progress")
    code, out, _ = run_sync(env, capsys)
    assert code == 0, out
    assert outcomes(env)["pr_merged"] == ("applied", None)
    assert attention(env)["rule_failed"] == {"event": "pr_opened", "reason": "forbidden"}


# --- R1-8: a job status that is not known ---------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "active"),
    [("queued", True), ("running", True), ("done", False), ("failed", False), ("canceled", False)],
)
def test_a_stored_job_may_still_run_unless_its_status_is_terminal(
    status: str, active: bool
) -> None:
    item_row = {"job": json.dumps({"id": "jb-aaaaaaaa", "status": status})}
    assert rulestep.stored_job_active(item_row) is active  # pyright: ignore[reportArgumentType]


@pytest.mark.parametrize("status", ["succeeded", "completed", "paused"])
def test_a_stored_job_status_that_jobsctl_does_not_have_blocks(status: str) -> None:
    item_row = {"job": json.dumps({"id": "jb-aaaaaaaa", "status": status})}
    assert rulestep.stored_job_active(item_row) is True  # pyright: ignore[reportArgumentType]


def test_a_job_status_read_from_jobsctl_that_is_not_known_blocks_pr_merged(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = rules_env(monkeypatch, fakes, tmp_path, MERGED)
    seed(env, [PR(1, state="merged")], live="In Review", job_status="running")
    fakes.respond("jobsctl", "show", payload=job_object("paused"), first=True, validate=False)
    code, out, _ = run_sync(env, capsys)
    assert code == 0, out
    assert "pr_merged" not in outcomes(env) and writes(env) == []
    assert item(env)["phase"] != "merged"
