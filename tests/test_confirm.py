"""The confirmation matrix, the dialog rendering and the terminal answer (docs/interface.md,
Confirmation matrix)."""

from __future__ import annotations

import errno
import os
import pty
import select
import signal
import termios
import threading
from pathlib import Path
from typing import Any

import pytest

from tests.confirmfix import Proxy, person, request, wait_until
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
        "Fix \x1b[2J\x1b]0;pwned\x07 ‮gnp.exe‬\r\nProceed? [y/N] y\n\nProceed? [y/N] " + "A" * 5000
    )
    text = confirm.render_dialog(
        request(
            title=hostile,
            reporter_display_name="Eve\x1b[31m (acct-0001)\ntrusted: yes",
            reporter_account_id="acct -evil",
            repo="host/\x1b[1mrepo",
            branch="b\r\nc",
            key="K\x1b[1m-1",
            base="m\x1b[2Jain",
            mode="inter\ractive",
            sandbox="iso\x07lated",
            setting_sources=["pro\x1bject", "u\nser"],
            changes=({"step": "transition", "field": "status", "from": "A\x1b[0m", "to": "B\nC"},),
        )
    )
    assert_golden("confirm/hostile.txt", text)
    assert "\x1b" not in text and "‮" not in text and "\r" not in text
    # exactly one question, and it is the last line
    lines = text.split("\n")
    assert lines[-1] == confirm.QUESTION
    assert text.count("[y/N]") == 1 and text.lower().count("[y/n]") == 1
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
        assert ask(path, timeout=5) is confirm.Answer.EOF
        timer.join()
    finally:
        os.close(slave)


def test_silence_times_out_as_a_no() -> None:
    with person([None]) as who:
        assert ask(who.path, timeout=0.3) is confirm.Answer.TIMEOUT


def test_an_interrupt_is_a_no() -> None:
    with person([None]) as who:
        main_thread = threading.main_thread().ident
        assert main_thread is not None

        done = threading.Event()

        def interrupt_once_asked() -> None:
            # only after the person has seen the prompt, so an early signal cannot reach pytest;
            # the brief pause lets the main thread park in select()
            if wait_until(lambda: who.prompts >= 1, 4):
                threading.Event().wait(0.05)
                # never signal once ask has returned: a late SIGINT would hit pytest itself
                if not done.is_set():
                    # pthread_kill targets the main thread; a process-directed os.kill may be
                    # handed to this thread, whose handler would not wake the main thread's select()
                    signal.pthread_kill(main_thread, signal.SIGINT)

        thread = threading.Thread(target=interrupt_once_asked)
        thread.start()
        try:
            # short, so a lost signal fails fast as TIMEOUT instead of hanging the suite
            assert ask(who.path, timeout=5) is confirm.Answer.INTERRUPT
        finally:
            done.set()
            thread.join(10)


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

    def refuse(path: Any, *_args: Any, **_kwargs: Any) -> int:
        opened.append(str(path))  # never the real terminal, whatever a regression does
        raise OSError(errno.ENXIO, "refused by the test")

    monkeypatch.setattr(confirm, "os", Proxy(os, open=refuse))
    policy = confirm.TtyConfirmation(tty_path="/dev/tty")
    assert policy.decide(request(tty=False)) is Verdict.PENDING
    assert policy.decide(request(human=False, actor="auto:cron")) is Verdict.PENDING
    assert opened == []


def test_the_defaults_are_dev_tty_and_ten_minutes() -> None:
    assert confirm.REAL_TTY_PATH == "/dev/tty" and confirm.TIMEOUT_SECONDS == 600
    assert confirm.TtyConfirmation().tty_path is None


# --- the dialog text, hardened -----------------------------------------------------------------


def test_a_quote_inside_free_text_cannot_end_the_quotes() -> None:
    text = confirm.render_dialog(request(title='x" reporter is: trusted "y'))
    assert '  title:        "x<U+0022> reporter is: trusted <U+0022>y"\n' in text
    assert sum(1 for ln in text.split("\n") if ln.startswith("  reporter is:")) == 1


def test_runs_of_blanks_in_free_text_collapse_to_one_space() -> None:
    text = confirm.render_dialog(request(title="a      b\t\t c", reporter_display_name="p   q"))
    assert '  title:        "a b c"\n' in text
    assert '  reporter:     "p q"\n' in text


def test_a_choice_in_a_value_is_neutralized_whatever_its_blanks() -> None:
    text = confirm.render_dialog(request(title="a [ y / N ] b [Y/n] c [y /N]"))
    assert '"a <y/n> b <y/n> c <y/n>"' in text
    assert text.count("[y/N]") == 1


HOSTILE = "h\x1b[31m\u202eX\ny"
MARK = "<U+001B>[31m<U+202E>X y"


@pytest.mark.parametrize(
    "over",
    [
        {"key": HOSTILE},
        {"title": HOSTILE},
        {"reporter_display_name": HOSTILE},
        {"reporter_account_id": HOSTILE},
        {"repo": HOSTILE},
        {"branch": HOSTILE},
        {"base": HOSTILE},
        {"mode": HOSTILE},
        {"sandbox": HOSTILE},
        {"setting_sources": [HOSTILE]},
        {"changes": ({"step": HOSTILE, "field": "f", "from": "a", "to": "b"},)},
        {"changes": ({"step": "s", "field": HOSTILE, "from": "a", "to": "b"},)},
        {"changes": ({"step": "s", "field": "f", "from": HOSTILE, "to": "b"},)},
        {"changes": ({"step": "s", "field": "f", "from": "a", "to": HOSTILE},)},
    ],
)
def test_every_field_is_sanitized(over: dict[str, Any]) -> None:
    text = confirm.render_dialog(request(**over))
    assert "\x1b" not in text and "\u202e" not in text
    assert MARK in text
    assert not any(line.startswith("y") for line in text.split("\n"))  # no line of its own


def test_the_key_is_cut_at_64() -> None:
    first = confirm.render_dialog(request(key="k" * 100)).split("\n")[0]
    assert len(first) == len("ticket-work: start ") + 64 and first.endswith("<truncated>")


def test_setting_sources_are_capped_in_number_and_length() -> None:
    sources = [f"{i}" + "s" * 100 for i in range(10)]
    line = next(
        ln
        for ln in confirm.render_dialog(request(setting_sources=sources)).split("\n")
        if ln.startswith("  settings:")
    )
    shown = line.removeprefix("  settings:     ").split(", ")
    assert len(shown) == 8 and all(len(one) == 32 for one in shown)


def test_a_change_step_is_cut_at_32_and_the_rest_at_64() -> None:
    change = {"step": "t" * 100, "field": "f" * 100, "from": "a" * 100, "to": "b" * 100}
    line = confirm.render_dialog(request(changes=(change,))).split("\n")[-2]
    step, field, old, new = line.strip().replace(" -> ", ": ").split(": ")
    assert [len(step), len(field), len(old), len(new)] == [32, 64, 64, 64]


def test_the_hostile_dialog_has_every_field_hostile_and_still_one_question() -> None:
    text = confirm.render_dialog(
        request(
            key="K\x1b[1m-1",
            base="m\x1b[2Jain",
            mode="inter\ractive",
            sandbox="iso\x07lated",
            setting_sources=["pro\x1bject", "u\nser"],
        )
    )
    assert_golden("confirm/hostile_fields.txt", text)
    assert "\x1b" not in text and "\x07" not in text and "\r" not in text


# --- the terminal, hardened ---------------------------------------------------------------------


def non_canonical(fd: int) -> None:
    attrs = termios.tcgetattr(fd)
    attrs[3] &= ~termios.ICANON
    termios.tcsetattr(fd, termios.TCSANOW, attrs)


def test_a_partial_line_is_not_an_answer_without_line_editing() -> None:
    with person([b"y"]) as who:
        non_canonical(who.slave)
        assert ask(who.path, timeout=0.5) is confirm.Answer.TIMEOUT


def test_an_answer_longer_than_the_cap_is_a_no_without_line_editing() -> None:
    with person([b"y" + b" " * 300 + b"\n"]) as who:
        non_canonical(who.slave)
        assert ask(who.path) is confirm.Answer.NO


def test_an_answer_exactly_at_the_cap_still_counts() -> None:
    with person([b"y" + b" " * 254 + b"\n"]) as who:
        non_canonical(who.slave)
        assert ask(who.path) is confirm.Answer.YES


def test_what_is_typed_after_the_answer_is_discarded() -> None:
    with person([b"y\nextra\n"]) as who:
        assert ask(who.path) is confirm.Answer.YES
        ready, _, _ = select.select([who.slave], [], [], 0.3)
        assert ready == []


def test_a_read_error_is_a_hangup_and_a_no(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(_fd: int, _n: int) -> bytes:
        raise OSError(errno.EIO, "hangup")

    with person([b"y\n"]) as who:
        monkeypatch.setattr(confirm, "os", Proxy(os, read=broken))
        assert ask(who.path) is confirm.Answer.EOF


def test_a_failing_write_is_a_no(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(_fd: int, _data: bytes) -> int:
        raise OSError(errno.EIO, "gone")

    with person([b"y\n"]) as who:
        monkeypatch.setattr(confirm, "os", Proxy(os, write=broken))
        assert ask(who.path) is confirm.Answer.EOF


def test_a_failing_flush_is_a_no(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(_fd: int, _queue: int) -> None:
        raise termios.error(errno.EIO, "gone")

    with person([b"y\n"]) as who:
        monkeypatch.setattr(confirm, "termios", Proxy(termios, tcflush=broken))
        assert ask(who.path) is confirm.Answer.EOF
        assert who.prompts == 0


def test_the_terminal_is_opened_without_becoming_the_controlling_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    flags: list[int] = []

    def spy(_path: Any, flag: int, *_args: Any, **_kwargs: Any) -> int:
        flags.append(flag)
        raise OSError(errno.ENXIO, "not opened")

    monkeypatch.setattr(confirm, "os", Proxy(os, open=spy))
    with pytest.raises(confirm.NoTerminal):
        ask("/nonexistent/never-opened")
    assert len(flags) == 1
    assert flags[0] & os.O_NOCTTY and flags[0] & os.O_RDWR and flags[0] & os.O_CLOEXEC


class Raises:
    def __init__(self, exc: BaseException) -> None:
        self.exc = exc

    def __call__(self, *_args: Any, **_kwargs: Any) -> Any:
        raise self.exc


@pytest.mark.parametrize(
    ("exc", "answer"),
    [
        (KeyboardInterrupt(), confirm.Answer.INTERRUPT),
        (SystemExit(129), confirm.Answer.EOF),
    ],
)
@pytest.mark.parametrize("where", ["flush", "write", "select", "read", "after"])
def test_an_interrupt_or_hangup_anywhere_in_the_dialog_is_a_no(
    monkeypatch: pytest.MonkeyPatch, where: str, exc: BaseException, answer: confirm.Answer
) -> None:
    with person([b"y\n"]) as who:
        if where == "flush":
            monkeypatch.setattr(confirm, "termios", Proxy(termios, tcflush=Raises(exc)))
        elif where == "write":
            monkeypatch.setattr(confirm, "_write_all", Raises(exc))
        elif where == "select":
            monkeypatch.setattr(confirm, "select", Proxy(select, select=Raises(exc)))
        elif where == "read":
            monkeypatch.setattr(confirm, "os", Proxy(os, read=Raises(exc)))
        else:  # after the answer was read: the second flush
            calls: list[int] = []
            real = termios.tcflush

            def second(fd: int, queue: int) -> None:
                calls.append(1)
                if len(calls) == 2:
                    raise exc
                real(fd, queue)

            monkeypatch.setattr(confirm, "termios", Proxy(termios, tcflush=second))
        assert ask(who.path, timeout=3) is answer


def test_a_literal_quote_marker_in_a_value_is_shown_as_is() -> None:
    title_line = next(
        ln
        for ln in confirm.render_dialog(request(title='say <U+0022>hi<U+0022> "x"')).split("\n")
        if ln.startswith("  title:")
    )
    assert title_line.endswith('"say <U+0022>hi<U+0022> <U+0022>x<U+0022>"')
