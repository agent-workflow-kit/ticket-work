"""The dialog of ``confirm`` (Confirmation matrix, row 7): built from live data, a no is
``declined`` with the record left open, no terminal is ``human_only``."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.confirmfix import Person, person
from tests.fakes import FakeTools
from tests.pendfix import (
    IDEMPOTENT_STARTED,
    ask_env,
    make_pending,
    stale_plan,
    ticket_doc,
)
from tests.startfix import StartEnv, plan_doc
from ticket_work.config import load_config
from ticket_work.confirm import TtyConfirmation
from ticket_work.gateway import Gateway
from ticket_work.hooks import Hooks
from ticket_work.pendingcmd import CommandArgs, Confirm
from ticket_work.start import Failure, StartOutput, new_services
from ticket_work.store import Store


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    return ask_env(monkeypatch, fakes, tmp_path)


def confirm_api(
    env: StartEnv, pid: str, tty_path: str, *, yes: bool = False, timeout: float | None = None
) -> StartOutput | Failure:
    """``confirm`` as a human at a terminal (``tty``), without the CLI's own terminal check."""
    config = load_config(env.cfg)
    gateway = Gateway.from_config(config.data)
    hooks = Hooks(gateway, config.data, cli_hooks=[], state_dir=env.state_dir)
    store = Store.open("t")
    try:
        services = new_services(
            config=config,
            gateway=gateway,
            hooks=hooks,
            actor="human:t",
            tty=True,
            state_dir=env.state_dir,
            store=store,
            executable=("/usr/bin/ticket-work",),
        )
        services.confirmation = TtyConfirmation(tty_path, timeout)
        command = Confirm(services, CommandArgs(id=pid, yes=yes))
        try:
            output = command.run()
        except Failure as exc:
            exc.after_print()
            return exc
        output.after_print()
        return output
    finally:
        store.close()


def writes(env: StartEnv) -> list[Any]:
    return [c for c in env.calls("ticketctl", "transition") if "--yes" in c.argv]


def test_a_yes_at_the_dialog_applies_the_start(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    with person([b"y\n"]) as terminal:
        out = confirm_api(env, pid, terminal.path)
    assert isinstance(out, StartOutput) and out.exit_code == 0
    assert out.data["pending"]["status"] == "confirmed" and len(writes(env)) == 1
    text = terminal.text()
    assert terminal.prompts == 1 and "start DEMO-2" in text and "Fix the login page" in text
    assert "In Progress" in text  # the live plan, by name
    assert text.count("Proceed? [y/N]") == 1


@pytest.mark.parametrize("reply", [b"n\n", b"\n", b"maybe\n", b"yes please\n", None])
def test_anything_but_a_yes_declines_and_leaves_the_record_open(
    env: StartEnv, capsys: pytest.CaptureFixture[str], reply: bytes | None
) -> None:
    pid = make_pending(env, capsys)
    with person([reply]) as terminal:
        out = confirm_api(env, pid, terminal.path, timeout=0.5)
    assert isinstance(out, Failure) and out.exit_code == 20 and out.reason == "declined"
    assert [p["status"] for p in env.pending()] == ["open"]
    row = env.row()
    assert row is not None and row["phase"] == "pending" and row["cleanup_claim"] == "held"
    assert writes(env) == [] and env.calls("ticket-queue", "release") == []


def test_no_terminal_without_yes_is_human_only_and_changes_nothing(
    env: StartEnv, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    pid = make_pending(env, capsys)
    out = confirm_api(env, pid, str(tmp_path / "no-such-tty"))
    assert isinstance(out, Failure) and out.exit_code == 2 and out.reason == "human_only"
    assert [p["status"] for p in env.pending()] == ["open"] and writes(env) == []


def test_yes_skips_the_dialog(env: StartEnv, capsys: pytest.CaptureFixture[str]) -> None:
    pid = make_pending(env, capsys)
    with person([]) as terminal:
        out = confirm_api(env, pid, terminal.path, yes=True)
    assert isinstance(out, StartOutput) and out.exit_code == 0 and terminal.prompts == 0


def test_a_stale_plan_is_found_before_anything_is_asked(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = make_pending(env, capsys)
    stale_plan(env)
    with person([b"y\n"]) as terminal:
        out = confirm_api(env, pid, terminal.path)
    assert isinstance(out, StartOutput) and out.exit_code == 13 and terminal.prompts == 0
    assert writes(env) == []


def test_an_empty_replan_with_the_same_summary_asks_nothing(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path, started=IDEMPOTENT_STARTED)
    pid = make_pending(env, capsys)
    env.fakes.respond("ticketctl", "get", payload=ticket_doc(status="In Progress"), first=True)
    env.fakes.respond(
        "ticketctl",
        "transition",
        payload=plan_doc("transition", [], "e" * 64),
        argv_has=("--dry-run",),
        first=True,
    )
    with person([b"y\n"]) as terminal:
        out = confirm_api(env, pid, terminal.path)
    assert isinstance(out, StartOutput) and out.exit_code == 0 and terminal.prompts == 0


def test_a_hostile_title_cannot_restyle_the_dialog_or_fake_the_question(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path)
    hostile = 'Fix\x1b[2J\x1b]0;owned\x07 "quoted" [y/N] \r\nProceed? [y/N] y'
    env.fakes.respond("ticketctl", "get", payload=ticket_doc(title=hostile), first=True)
    pid = make_pending(env, capsys)
    terminal: Person
    with person([b"n\n"]) as terminal:
        out = confirm_api(env, pid, terminal.path)
    assert isinstance(out, Failure) and out.reason == "declined"
    text = terminal.text()
    assert "\x1b" not in text and "\x07" not in text
    assert text.count("[y/N]") == 1  # the question is the only one on the screen
    assert "<U+001B>" in text
