"""The ``stopped`` event of ``stop``: the board's rule follows the Confirmation matrix like every
rule, and its outcome never undoes the stop (docs/interface.md: stop, Apply outcomes)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.confirmfix import person
from tests.fakes import FakeTools
from tests.pendfix import confirm, reject
from tests.startfix import KEY, StartEnv, plan_doc
from tests.stopfix import (
    SHA_C,
    STOPPED_ASK,
    STOPPED_AUTO,
    STOPPED_COMMENT,
    STOPPED_FROM,
    attention,
    events,
    phase,
    prime_rule,
    releases,
    stop,
    stop_api,
    stop_env,
    writes,
)
from ticket_work.start import StartOutput


def env_with(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    rule: str,
    *,
    live: str = "In Progress",
    comment: bool = False,
    **columns: Any,
) -> StartEnv:
    env = stop_env(monkeypatch, fakes, tmp_path, rule=rule, **columns)
    prime_rule(env, live=live, comment=comment)
    return env


def event_of(env: StartEnv) -> tuple[str, str | None]:
    (found,) = events(env)
    assert found["event"] == "stopped" and found["event_key"] == "once"
    return found["outcome"], found["reason"]


def test_an_auto_rule_applies_the_transition_with_the_live_status_as_its_guard(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = env_with(monkeypatch, fakes, tmp_path, STOPPED_AUTO)
    code, out = stop(env, capsys)
    assert code == 0, out
    assert out["work"]["phase"] == "stopped" and out["pending"] is None
    assert [a["step"] for a in out["applied"]] == ["assign", "transition"]
    (sent,) = writes(env)
    assert "--to=To Do" in sent.argv and "--if-status=In Progress" in sent.argv
    assert "--yes" in sent.argv and any(a.startswith("--expect-plan=") for a in sent.argv)
    assert event_of(env) == ("applied", None)
    row = env.row()
    assert row is not None and row["last_written_status"] == "To Do"
    actions = [r["action"] for r in env.audit() if r["result"] == "ok"]
    assert "transition" in actions and actions.index("claim_release") < actions.index("transition")


def test_the_item_stays_stopped_and_the_event_is_final(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = env_with(monkeypatch, fakes, tmp_path, STOPPED_AUTO)
    assert stop(env, capsys)[0] == 0
    assert stop(env, capsys)[0] == 0  # a second stop is unchanged and writes nothing
    assert len(writes(env)) == 1


def test_a_rule_that_asks_with_no_terminal_records_a_pending_transition(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = env_with(monkeypatch, fakes, tmp_path, STOPPED_ASK)
    code, out = stop(env, capsys)
    assert code == 13, out
    assert out["work"]["phase"] == "stopped" and out["stopped"] is True
    record = out["pending"]
    assert record["action"] == "transition" and record["event"] == "stopped"
    assert record["status"] == "open"
    assert writes(env) == []
    assert event_of(env) == ("pending", None)
    assert [p["id"] for p in env.pending()] == [record["id"]]
    assert len(releases(env)) == 1  # the claim went first: stop never holds a claim for a record


def test_an_automated_actor_gets_a_pending_record_too(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = env_with(monkeypatch, fakes, tmp_path, STOPPED_ASK)
    code, out = stop(env, capsys, actor="auto:cron")
    assert code == 13 and out["pending"]["actor"] == "auto:cron" and writes(env) == []


def test_confirm_applies_the_record_without_a_claim(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = env_with(monkeypatch, fakes, tmp_path, STOPPED_ASK)
    _, out = stop(env, capsys)
    pid = out["pending"]["id"]
    code, done = confirm(env, capsys, pid)
    assert code == 0, done
    assert done["pending"]["status"] == "confirmed" and done["new_pending"] is None
    assert [a["step"] for a in done["applied"]] == ["assign", "transition"]
    assert len(writes(env)) == 1
    assert env.calls("ticket-queue", "claim") == []  # a stopped item holds none to renew
    assert event_of(env) == ("applied", None)
    assert phase(env) == "stopped"


def test_a_changed_plan_makes_a_new_record_and_applies_nothing(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = env_with(monkeypatch, fakes, tmp_path, STOPPED_ASK)
    _, out = stop(env, capsys)
    pid = out["pending"]["id"]
    env.fakes.respond(
        "ticketctl",
        "transition",
        payload=plan_doc(
            "transition", [{"kind": "transition", "transition_id": "9", "to": "To Do"}], "f" * 64
        ),
        argv_has=("--dry-run",),
        first=True,
    )
    code, done = confirm(env, capsys, pid)
    assert code == 13 and done["pending"]["status"] == "rejected"
    assert done["new_pending"]["status"] == "open" and done["new_pending"]["id"] != pid
    assert done["pending"]["details"].get("superseded_by") == done["new_pending"]["id"]
    assert writes(env) == []


def test_reject_marks_the_event_declined(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = env_with(monkeypatch, fakes, tmp_path, STOPPED_ASK)
    _, out = stop(env, capsys)
    code, _ = reject(env, capsys, out["pending"]["id"])
    assert code == 0 and event_of(env) == ("declined", None)
    assert writes(env) == []


def test_a_yes_at_the_dialog_applies_and_a_no_declines(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = env_with(monkeypatch, fakes, tmp_path, STOPPED_ASK)
    with person([b"n\n"]) as terminal:
        out = stop_api(env, terminal.path)
    assert isinstance(out, StartOutput) and out.exit_code == 0 and terminal.prompts == 1
    assert writes(env) == [] and event_of(env) == ("declined", None)
    assert phase(env) == "stopped" and env.pending() == []  # a no is never stored as pending


def test_a_yes_at_the_dialog_writes(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = env_with(monkeypatch, fakes, tmp_path, STOPPED_ASK)
    with person([b"y\n"]) as terminal:
        out = stop_api(env, terminal.path)
    assert isinstance(out, StartOutput) and out.exit_code == 0
    assert len(writes(env)) == 1 and event_of(env) == ("applied", None)


def test_yes_skips_the_dialog_for_a_human(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = env_with(monkeypatch, fakes, tmp_path, STOPPED_ASK)
    code, _ = stop(env, capsys, "--yes")
    assert code == 0 and len(writes(env)) == 1


def test_a_from_that_does_not_match_skips_without_a_write(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = env_with(monkeypatch, fakes, tmp_path, STOPPED_FROM)
    code, out = stop(env, capsys)
    assert code == 0 and out["pending"] is None and writes(env) == []
    assert event_of(env) == ("skipped", "from_mismatch")
    assert phase(env) == "stopped"


def test_a_ticket_already_at_the_target_is_applied_unchanged(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = env_with(monkeypatch, fakes, tmp_path, STOPPED_FROM, live="To Do")
    env.fakes.respond(
        "ticketctl", "transition", payload=plan_doc("transition", [], "0" * 64),
        argv_has=("--dry-run",), first=True,
    )  # fmt: skip
    code, _ = stop(env, capsys)
    assert code == 0 and writes(env) == []
    assert event_of(env) == ("applied", "unchanged") or event_of(env)[0] == "applied"


def test_a_veto_ends_with_exit_11_and_the_item_is_still_stopped(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = env_with(monkeypatch, fakes, tmp_path, STOPPED_AUTO)
    env.extra_args = ["--hook", "pre-transition=/bin/sh -c 'exit 1'"]
    code, out = stop(env, capsys)
    assert code == 11 and out["error"]["code"] == "hook_vetoed"
    assert phase(env) == "stopped" and writes(env) == []
    assert event_of(env) == ("skipped", "vetoed")
    assert len(releases(env)) == 1  # the stop itself is done


def test_an_escalation_by_a_hook_records_a_pending_transition(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = env_with(monkeypatch, fakes, tmp_path, STOPPED_AUTO)
    env.extra_args = ["--hook", "pre-transition=/bin/sh -c 'exit 13'"]
    code, out = stop(env, capsys)
    assert code == 13 and out["pending"]["escalated_by"] == "pre-transition"
    assert writes(env) == [] and phase(env) == "stopped"


def test_a_write_that_stays_stale_twice_is_the_transient_exit_12_not_the_lower_exit_20(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = env_with(monkeypatch, fakes, tmp_path, STOPPED_AUTO)
    env.fakes.fail_error(
        "ticketctl",
        20,
        "refused",
        command="transition",
        argv_has=("--yes",),
        reason="stale_ticket",
        validate=False,
        first=True,
    )  # every write is stale: the re-plan is stale again
    code, out = stop(env, capsys)
    error = out["error"]
    assert code == 12 and error["code"] == "lower_failed" and error["reason"] == "stale_ticket"
    assert error["details"]["cause"] == "stale_twice"
    assert len(writes(env)) == 2 and phase(env) == "stopped"
    assert event_of(env)[0] == "failed"  # a stopped item is not evaluated again


def test_a_lower_failure_of_the_write_does_not_undo_the_stop(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = env_with(monkeypatch, fakes, tmp_path, STOPPED_AUTO)
    env.fakes.fail_exit("ticketctl", 12, "transition", argv_has=("--yes",), first=True)
    code, out = stop(env, capsys)
    assert code == 12 and "error" in out
    assert phase(env) == "stopped" and len(releases(env)) == 1
    assert event_of(env)[0] == "failed"
    assert attention(env) == []  # a stopped item takes no attention for its rule


def test_an_unknown_outcome_is_sent_again_with_the_same_plan(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = env_with(monkeypatch, fakes, tmp_path, STOPPED_AUTO)
    env.fakes.fail_error(
        "ticketctl", 12, "outcome_unknown", command="transition", argv_has=("--yes",), first=True,
        nth=1,
    )  # fmt: skip
    code, out = stop(env, capsys)
    assert code == 0, out
    sent = writes(env)
    assert len(sent) == 2
    assert {a for a in sent[0].argv if a.startswith("--expect-plan")} == {
        a for a in sent[1].argv if a.startswith("--expect-plan")
    }
    assert {a["status"] for a in out["applied"]} == {"applied"}


def test_a_rule_with_a_comment_posts_one_comment_with_the_documented_dedupe_key(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import hashlib

    env = env_with(monkeypatch, fakes, tmp_path, STOPPED_COMMENT, comment=True)
    code, out = stop(env, capsys)
    assert code == 0, out
    posted = [c for c in env.calls("ticketctl", "comment") if "--yes" in c.argv]
    assert len(posted) == 1
    expected = "ticket-work:" + hashlib.sha256(f"main:{KEY}:stopped:once".encode()).hexdigest()[:32]
    assert f"--dedupe-key={expected}" in posted[0].argv
    assert f"--expect-plan={SHA_C}" in posted[0].argv
    assert [a["step"] for a in out["applied"]] == ["assign", "transition", "add_comment"]
    assert not list((env.state_dir / "prompts").glob("*"))  # the body file is gone again


def test_the_post_status_hook_names_the_event_and_outcome(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from tests.startfix import install_outbox_spy

    seen = install_outbox_spy(monkeypatch)
    env = env_with(monkeypatch, fakes, tmp_path, STOPPED_AUTO)
    assert stop(env, capsys)[0] == 0
    status = [p for h, p in seen if h == "post-status"]
    assert [(p["event"], p["rule"], p["outcome"]) for p in status] == [
        ("stopped", "stopped", "applied")
    ]
    assert status[0]["phase"] == "stopped"
    assert json.dumps(status).count("In Progress") == 0  # no ticket text in a hook payload
