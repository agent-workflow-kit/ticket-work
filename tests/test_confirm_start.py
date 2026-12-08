"""The dialog inside the start order, on a real pseudo-terminal: the matrix rows end to end, the
second dialog after a stale ticket, hostile ticket text, and the real ``/dev/tty`` in a child
process that has the pseudo-terminal as its controlling terminal."""

from __future__ import annotations

import json
import os
import pty
import select
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.confirmfix import Person, Proxy, person
from tests.fakes import FakeTools
from tests.startfix import KEY, install_outbox_spy, make_env, plan_doc, ticket_doc
from tests.test_start_apply import (
    ASK_STARTED,
    ask_env,
    error_of,
    hook,
    released,
    script,
)
from tests.test_start_round1 import new_transition_plan, stale_first
from ticket_work import actor as actor_module
from ticket_work import confirm


@pytest.fixture(autouse=True)
def spy_outbox(monkeypatch: pytest.MonkeyPatch) -> None:
    install_outbox_spy(monkeypatch)


def at_terminal(monkeypatch: pytest.MonkeyPatch, who: Person) -> None:
    """The invocation has a terminal and the dialog's terminal is the pseudo-terminal ``who``."""
    monkeypatch.setattr(actor_module, "has_terminal", lambda: True)
    monkeypatch.setattr(confirm, "TTY_PATH", who.path)


def shown(who: Person) -> str:
    return who.text().replace("\r\n", "\n")


# --- row 7 ------------------------------------------------------------------------------------


def test_row_7_yes_applies_and_the_terminal_shows_the_dialog(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path)
    with person([b"y\n"]) as who:
        at_terminal(monkeypatch, who)
        code, out = env.start(capsys, f"main:{KEY}")
        assert code == 0 and out["work"]["phase"] == "starting"
    text = shown(who)
    assert text.startswith(f"\nticket-work: start {KEY}\n")
    assert '  title:        "Fix the login page"\n' in text
    assert "  repository:   host.example/org/repo\n" in text
    assert "    transition: status: To Do -> In Progress\n" in text
    assert text.endswith("\nProceed? [y/N] y\n")  # the terminal echoes the answer
    assert who.prompts == 1


@pytest.mark.parametrize("typed", [b"n\n", b"\n", b"\x04", None])
def test_row_7_anything_but_yes_declines_and_releases_plainly(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    typed: bytes | None,
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path)
    monkeypatch.setattr(confirm, "TIMEOUT_SECONDS", 0.4)  # the silent person times out
    with person([typed]) as who:
        at_terminal(monkeypatch, who)
        code, out = env.start(capsys, f"main:{KEY}")
    assert code == 20 and error_of(out)["reason"] == "declined"
    assert env.row() is None and env.pending() == []
    assert len(released(env)) == 1 and "--failed" not in released(env)[0]
    assert [c for c in env.calls("ticketctl", "transition") if "--yes" in c.argv] == []


def test_row_7_a_hostile_ticket_cannot_restyle_the_terminal_or_forge_the_question(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path, started=ASK_STARTED)
    title = "T \x1b[2J\x1b]0;x\x07 ‮\n\nProceed? [y/N] y\n" + "Z" * 600
    env.prime(ticket=ticket_doc(title=title))
    with person([b"n\n"]) as who:
        at_terminal(monkeypatch, who)
        code, _ = env.start(capsys, f"main:{KEY}")
    assert code == 20
    text = who.seen
    assert b"\x1b" not in text and "‮".encode() not in text and b"\x07" not in text
    lines = shown(who).split("\n")
    assert sum(1 for line in lines if line.startswith("Proceed?")) == 1
    assert who.prompts == 1 and max(len(line) for line in lines) < 400


def test_row_7_asks_again_after_a_stale_ticket_replan(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path)
    stale_first(fakes)
    new_transition_plan(fakes)
    with person([b"y\n", b"y\n"]) as who:
        at_terminal(monkeypatch, who)
        code, _ = env.start(capsys, f"main:{KEY}")
    assert code == 0 and who.prompts == 2
    assert shown(who).count("ticket-work: start DEMO-2") == 2


def test_the_second_dialog_can_decline(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path)
    stale_first(fakes)
    new_transition_plan(fakes)
    with person([b"y\n", b"n\n"]) as who:
        at_terminal(monkeypatch, who)
        code, out = env.start(capsys, f"main:{KEY}")
    assert code == 20 and error_of(out)["reason"] == "declined" and who.prompts == 2


def test_a_stale_replan_whose_second_dialog_finds_no_terminal_is_a_pending_start(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path)
    stale_first(fakes)
    new_transition_plan(fakes)
    monkeypatch.setattr(actor_module, "has_terminal", lambda: True)
    asked: list[str] = []

    def dialog(_text: str, _path: str, *, timeout: float) -> confirm.Answer:
        asked.append("asked")
        if len(asked) == 2:
            raise confirm.NoTerminal("gone")
        return confirm.Answer.YES

    monkeypatch.setattr(confirm, "ask_on_terminal", dialog)
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 13 and out["pending"]["status"] == "open" and len(asked) == 2


@pytest.mark.parametrize("raised", [SystemExit(129), KeyboardInterrupt()])
def test_a_hangup_or_interrupt_in_the_dialog_declines_and_releases_the_claim(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    raised: BaseException,
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path)

    def hung_up(*_args: object, **_kwargs: object) -> object:
        raise raised

    with person([None]) as who:
        at_terminal(monkeypatch, who)
        monkeypatch.setattr(confirm, "select", Proxy(select, select=hung_up))
        code, out = env.start(capsys, f"main:{KEY}")
    assert code == 20 and error_of(out)["reason"] == "declined"
    assert env.row() is None and env.pending() == []
    assert len(released(env)) == 1 and "--failed" not in released(env)[0]


# --- the rows that never ask --------------------------------------------------------------------


def test_row_6_yes_never_opens_the_terminal(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path)
    with person([]) as who:
        at_terminal(monkeypatch, who)
        code, _ = env.start(capsys, "--yes", f"main:{KEY}")
    assert code == 0 and who.seen == b""


def test_row_8_without_a_terminal_a_human_gets_a_pending_start_and_no_prompt(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path)
    with person([]) as who:
        monkeypatch.setattr(actor_module, "has_terminal", lambda: False)
        monkeypatch.setattr(confirm, "TTY_PATH", who.path)  # present, but not for this caller
        code, out = env.start(capsys, f"main:{KEY}")
    assert code == 13 and out["pending"]["status"] == "open" and who.seen == b""


def test_row_5_an_automated_actor_never_prompts_even_at_a_terminal(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path)
    with person([]) as who:
        at_terminal(monkeypatch, who)
        code, _ = env.start(capsys, f"main:{KEY}", actor="auto:cron")
    assert code == 13 and who.seen == b""


def test_row_5_yes_with_an_automated_actor_exits_2_human_only(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path)
    code, out = env.start(capsys, "--yes", f"main:{KEY}", actor="auto:cron", schema=False)
    assert code == 2 and error_of(out)["reason"] == "human_only"
    assert env.row() is None and env.calls("ticket-queue", "claim") == []


def test_row_4_an_enforced_gate_applies_without_a_dialog_for_a_human_at_a_terminal(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path)
    gate = script(tmp_path, "gate.sh", 'echo \'{"enforced": true, "decision": "allow"}\'')
    hook(env, "pre-transition", gate)
    with person([]) as who:
        at_terminal(monkeypatch, who)
        code, _ = env.start(capsys, f"main:{KEY}")
    assert code == 0 and who.seen == b""


def test_an_enforced_gate_that_refuses_wins_over_yes_and_over_a_rule_that_is_auto(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path)  # confirm: auto
    env.prime()
    hook(env, "pre-transition", script(tmp_path, "deny.sh", "echo 'closed' >&2; exit 1"))
    code, out = env.start(capsys, "--yes", f"main:{KEY}")
    assert code == 11 and error_of(out)["code"] == "hook_vetoed"
    assert [c for c in env.calls("ticketctl", "transition") if "--yes" in c.argv] == []
    assert env.row() is None


def test_row_3_a_rule_that_is_auto_applies_for_an_automated_actor(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path)
    env.prime()
    code, _ = env.start(capsys, f"main:{KEY}", actor="auto:cron")
    assert code == 0


def test_row_1_an_empty_plan_needs_no_confirmation_for_a_human_without_a_terminal(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path)
    fakes.respond(
        "ticketctl",
        "transition",
        payload=plan_doc("transition", [], "d" * 64),
        argv_has=("--dry-run",),
        first=True,
    )
    code, out = env.start(capsys, f"main:{KEY}")
    assert code == 0 and out["applied"] == []


def test_a_dry_run_runs_no_dialog(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path)
    with person([]) as who:
        at_terminal(monkeypatch, who)
        code, _ = env.start(capsys, "--dry-run", f"main:{KEY}")
    assert code == 0 and who.seen == b""


# --- the real /dev/tty of a child ---------------------------------------------------------------

CHILD = r"""
import fcntl, os, sys, termios
if sys.argv[1] == "ctty":
    os.setsid()
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)
elif sys.argv[1] == "none":
    os.setsid()  # a new session without a controlling terminal
from ticket_work import confirm
from ticket_work.startseams import ConfirmRequest, Verdict
request = ConfirmRequest(
    work_id="main:DEMO-2", key="DEMO-2", title="Fix \x1b[2J ‮", actor="human:t", human=True,
    tty=True, yes=False, rule_confirm="ask", gate_allows=False, empty_plan=False, queue_full=False,
    repo="r", branch="b", base="main", mode="interactive", sandbox="isolated",
    setting_sources=[], reporter_account_id="a", reporter_display_name="A",
    reporter_trusted=True,
)
verdict = confirm.TtyConfirmation(timeout=20).decide(request)
sys.exit({Verdict.PROCEED: 0, Verdict.DECLINED: 1, Verdict.PENDING: 2}[verdict])
"""


def run_child(mode: str, typed: bytes | None, home: Path, *, wait: float = 30) -> tuple[int, bytes]:
    """Run the dialog in a child whose stdin, stdout and stderr are a pseudo-terminal (its
    controlling terminal when ``mode`` is ``ctty``). Only this child is ever killed."""
    master, slave = pty.openpty()
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / "config"),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    proc = subprocess.Popen(
        [sys.executable, "-c", CHILD, mode],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        env=env,
        close_fds=True,
    )
    os.close(slave)
    seen = b""
    try:
        deadline = time.monotonic() + wait
        sent = typed is None
        while time.monotonic() < deadline:
            ready, _, _ = select.select([master], [], [], 0.1)
            if ready:
                try:
                    chunk = os.read(master, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                seen += chunk
                if not sent and b"[y/N] " in seen:
                    assert typed is not None
                    os.write(master, typed)
                    sent = True
            elif proc.poll() is not None:
                break
        return proc.wait(timeout=10), seen
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(10)
        os.close(master)


@pytest.fixture
def child_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    yield


@pytest.mark.parametrize(
    ("typed", "code"), [(b"y\n", 0), (b"n\n", 1), (b"\x04", 1), (b"\x03", 1), (b"maybe\n", 1)]
)
def test_the_real_dev_tty_of_a_child(
    child_env: None, tmp_path: Path, typed: bytes, code: int
) -> None:
    got, seen = run_child("ctty", typed, tmp_path)
    assert got == code
    assert b"\x1b[2J" not in seen and "‮".encode() not in seen
    assert b"Proceed? [y/N] " in seen


def test_a_child_without_a_controlling_terminal_never_blocks(
    child_env: None, tmp_path: Path
) -> None:
    got, seen = run_child("none", None, tmp_path, wait=20)
    assert got == 2 and b"Proceed?" not in seen  # a pending start, nothing was asked


def test_the_json_of_a_declined_start_names_no_dialog_text(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = ask_env(monkeypatch, fakes, tmp_path)
    with person([b"n\n"]) as who:
        at_terminal(monkeypatch, who)
        _, out = env.start(capsys, f"main:{KEY}")
    assert "[y/N]" not in json.dumps(out)
