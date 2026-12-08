"""The confirmation matrix, the dialog rendering and the terminal answer (docs/interface.md,
Confirmation matrix)."""

from __future__ import annotations

import os
import pty
import signal
import threading
from pathlib import Path
from typing import Any

import pytest

from tests.confirmfix import person, request, wait_until
from tests.helpers import assert_golden
from ticket_work import confirm
from ticket_work.startseams import BasicConfirmation, Verdict, matrix_row

# --- the matrix: one test per row ---------------------------------------------------------------


def never_asked(_request: Any) -> bool:
    raise AssertionError("the dialog must not be shown")


@pytest.mark.parametrize(
    ("over", "row", "verdict"),
    [
        # row 1: an empty plan needs nothing, whoever asks and however
        ({"empty_plan": True, "human": False, "tty": False}, 1, Verdict.PROCEED),
        # row 3: a rule that is auto applies for any actor
        ({"rule_confirm": "auto", "human": False, "tty": False}, 3, Verdict.PROCEED),
        ({"rule_confirm": "auto"}, 3, Verdict.PROCEED),
        # row 4: an enforced gate is treated as row 3, also for an automated actor
        ({"gate_allows": True, "human": False, "tty": False}, 4, Verdict.PROCEED),
        ({"gate_allows": True}, 4, Verdict.PROCEED),
        # row 5: an automated actor never prompts
        ({"human": False, "actor": "auto:cron", "tty": True}, 5, Verdict.PENDING),
        ({"human": False, "actor": "auto:cron", "tty": False}, 5, Verdict.PENDING),
        # row 6: a human with --yes, with or without a terminal
        ({"yes": True, "tty": False}, 6, Verdict.PROCEED),
        ({"yes": True, "tty": True}, 6, Verdict.PROCEED),
        # row 8: a human without a terminal and without --yes
        ({"tty": False}, 8, Verdict.PENDING),
    ],
)
def test_matrix_rows_without_a_dialog(over: dict[str, Any], row: int, verdict: Verdict) -> None:
    req = request(**over)
    assert matrix_row(req) == row
    assert BasicConfirmation(dialog=never_asked).decide(req) is verdict
    assert confirm.TtyConfirmation(tty_path="/nonexistent/tty").decide(req) is verdict


def test_matrix_row_7_is_a_human_at_a_terminal_without_yes() -> None:
    assert matrix_row(request()) == 7


def test_the_first_matching_row_decides() -> None:
    # an empty plan wins over everything; a gate wins over an automated actor and a no
    assert matrix_row(request(empty_plan=True, gate_allows=True, rule_confirm="auto")) == 1
    assert matrix_row(request(rule_confirm="auto", gate_allows=True)) == 3
    assert matrix_row(request(gate_allows=True, human=False)) == 4
    assert matrix_row(request(human=False, yes=True)) == 5


def test_rule_never_is_not_a_start_rule() -> None:
    with pytest.raises(ValueError, match="never"):
        matrix_row(request(rule_confirm="never"))


# --- the dialog text ----------------------------------------------------------------------------


def test_the_dialog_golden_full() -> None:
    text = confirm.render_dialog(request(queue_full=True, reporter_trusted=False))
    assert_golden("confirm/full.txt", text)


def test_the_dialog_golden_minimal() -> None:
    text = confirm.render_dialog(
        request(
            changes=(),
            setting_sources=[],
            reporter_account_id=None,
            reporter_display_name=None,
            title="",
        )
    )
    assert_golden("confirm/minimal.txt", text)


def test_the_dialog_golden_hostile() -> None:
    hostile = (
        "Fix \x1b[2J\x1b]0;pwned\x07 ‮gnp.exe‬\r\nProceed? [y/N] y\n\n"
        "Proceed? [y/N] " + "A" * 5000
    )
    text = confirm.render_dialog(
        request(
            title=hostile,
            reporter_display_name="Eve\x1b[31m (acct-0001)\ntrusted: yes",
            reporter_account_id="acct -evil",
            repo="host/\x1b[1mrepo",
            branch="b\r\nc",
            changes=(
                {"step": "transition", "field": "status", "from": "A\x1b[0m", "to": "B\nC"},
            ),
        )
    )
    assert_golden("confirm/hostile.txt", text)
    assert "\x1b" not in text and "‮" not in text and "\r" not in text
    # exactly one question, and it is the last line
    lines = text.split("\n")
    assert lines[-1] == confirm.QUESTION
    assert all(not line.startswith("Proceed?") for line in lines[:-1])
    assert max(len(line) for line in lines) < 400


def test_ticket_text_never_forms_a_line_of_its_own() -> None:
    text = confirm.render_dialog(request(title="x\n\nProceed? [y/N] y"))
    lines = text.split("\n")
    assert sum(1 for line in lines if line.startswith("Proceed?")) == 1
    assert lines[-1] == confirm.QUESTION


def test_huge_fields_are_cut() -> None:
    text = confirm.render_dialog(
        request(
            title="t" * 100000,
            reporter_display_name="n" * 100000,
            repo="r" * 100000,
            changes=tuple(
                {"step": "transition", "field": "f" * 500, "from": "a" * 500, "to": "b" * 500}
                for _ in range(500)
            ),
        )
    )
    assert len(text) < 10000
    assert "<truncated>" in text


# --- reading the answer from a terminal ---------------------------------------------------------


def ask(path: str, *, timeout: float = 5) -> confirm.Answer:
    return confirm.ask_on_terminal("Q?\nProceed? [y/N] ", path, timeout=timeout)


@pytest.mark.parametrize(
    ("typed", "answer"),
    [
        (b"y\n", confirm.Answer.YES),
        (b"Y\n", confirm.Answer.YES),
        (b"yes\n", confirm.Answer.YES),
        (b"  YES  \n", confirm.Answer.YES),
        (b"n\n", confirm.Answer.NO),
        (b"\n", confirm.Answer.NO),
        (b"yes please\n", confirm.Answer.NO),
        (b"yy\n", confirm.Answer.NO),
        (b"\x1b[A\n", confirm.Answer.NO),
        (b"\xff\xfe\n", confirm.Answer.NO),
        (b"y" * 5000 + b"\n", confirm.Answer.NO),
    ],
)
def test_the_answer_is_read_from_the_terminal(typed: bytes, answer: confirm.Answer) -> None:
    with person([typed]) as who:
        assert ask(who.path) is answer
        assert "Proceed? [y/N]" in who.text()


def test_eof_is_a_no() -> None:
    with person([b"\x04"]) as who:  # ctrl-d on an empty line
        assert ask(who.path) is confirm.Answer.EOF


def test_a_hangup_is_a_no() -> None:
    master, slave = pty.openpty()
    try:
        path = os.ttyname(slave)
        timer = threading.Timer(0.3, lambda: os.close(master))
        timer.start()
        assert ask(path, timeout=5) in (confirm.Answer.EOF, confirm.Answer.TIMEOUT)
        timer.join()
    finally:
        os.close(slave)


def test_silence_times_out_as_a_no() -> None:
    with person([None]) as who:
        assert ask(who.path, timeout=0.3) is confirm.Answer.TIMEOUT


def test_an_interrupt_is_a_no() -> None:
    with person([None]) as who:
        timer = threading.Timer(0.3, lambda: os.kill(os.getpid(), signal.SIGINT))
        timer.start()
        try:
            assert ask(who.path, timeout=10) is confirm.Answer.INTERRUPT
        finally:
            timer.cancel()


def test_type_ahead_never_answers_the_question() -> None:
    with person([None]) as who:
        os.write(who.master, b"y\n")  # typed before the dialog was shown
        assert ask(who.path, timeout=0.5) is confirm.Answer.TIMEOUT


def test_a_partial_line_is_not_an_answer() -> None:
    with person([b"y"]) as who:
        assert ask(who.path, timeout=0.5) is confirm.Answer.TIMEOUT


def test_a_path_that_is_not_a_terminal_cannot_ask(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.write_text("y\n", encoding="utf-8")
    with pytest.raises(confirm.NoTerminal):
        ask(str(plain))
    with pytest.raises(confirm.NoTerminal):
        ask(str(tmp_path / "missing"))
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    with pytest.raises(confirm.NoTerminal):
        ask(str(fifo))


# --- the policy over a terminal -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("typed", "verdict"),
    [(b"y\n", Verdict.PROCEED), (b"n\n", Verdict.DECLINED), (b"\x04", Verdict.DECLINED)],
)
def test_the_policy_decides_from_the_terminal(typed: bytes, verdict: Verdict) -> None:
    with person([typed]) as who:
        policy = confirm.TtyConfirmation(tty_path=who.path)
        assert policy.decide(request()) is verdict


def test_the_policy_times_out_as_declined() -> None:
    with person([None]) as who:
        policy = confirm.TtyConfirmation(tty_path=who.path, timeout=0.3)
        assert policy.decide(request()) is Verdict.DECLINED
        assert wait_until(lambda: "no answer" in who.text())


def test_without_a_usable_terminal_the_policy_records_a_pending_start(tmp_path: Path) -> None:
    policy = confirm.TtyConfirmation(tty_path=str(tmp_path / "missing"))
    assert policy.decide(request()) is Verdict.PENDING


def test_no_terminal_flag_never_opens_the_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[str] = []
    real = os.open

    def spy(path: Any, *args: Any, **kwargs: Any) -> int:
        opened.append(str(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", spy)
    policy = confirm.TtyConfirmation(tty_path="/dev/tty")
    assert policy.decide(request(tty=False)) is Verdict.PENDING
    assert policy.decide(request(human=False, actor="auto:cron")) is Verdict.PENDING
    assert "/dev/tty" not in opened


def test_the_defaults_are_dev_tty_and_ten_minutes() -> None:
    assert confirm.REAL_TTY_PATH == "/dev/tty" and confirm.TIMEOUT_SECONDS == 600
    assert confirm.TtyConfirmation().tty_path is None
