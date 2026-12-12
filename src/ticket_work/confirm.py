"""The confirmation dialog (docs/interface.md, Confirmation matrix, row 7).

``TtyConfirmation`` is the real ``ConfirmationPolicy``: the matrix of ``startseams.matrix_row`` and,
for a human at a terminal without ``--yes``, a dialog on the controlling terminal (``/dev/tty``).

What the dialog shows is partly untrusted (the title, the reporter's name, host status and sprint
names), so every value goes through the one sanitizer and a length cap, and every value sits after
a fixed label on its own line: no ticket text can end a line, start a line of its own, restyle the
terminal or look like the question. The question is the last line and is written by this module.

The answer is read from the terminal itself, never from stdin: input typed before the dialog is
discarded, only a whole line answers, and only ``y`` or ``yes`` is a yes. End of input, silence for
the timeout, an interrupt, a hangup or any other text is a no. When the terminal cannot be opened
(or is not a terminal) nobody can be asked, which is the matrix's row 8: a pending start.
"""

from __future__ import annotations

import enum
import os
import re
import select
import termios
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .sanitize import sanitize_line, sanitize_text
from .startseams import ConfirmRequest, Verdict, matrix_row

REAL_TTY_PATH = "/dev/tty"
# Read at each decision, so tests point it at a pseudo-terminal (or nowhere).
TTY_PATH = REAL_TTY_PATH
TIMEOUT_SECONDS = 600.0  # the dialog times out after 10 minutes: a no
QUESTION = "Proceed? [y/N] "
MAX_ANSWER_BYTES = 256

TITLE_LIMIT = 200
VALUE_LIMIT = 120
CHANGE_LIMIT = 64
MAX_CHANGES = 20


class Answer(enum.Enum):
    YES = "yes"
    NO = "no"
    EOF = "eof"
    TIMEOUT = "timeout"
    INTERRUPT = "interrupt"


NOTES = {
    Answer.EOF: "no answer (end of input): not confirmed",
    Answer.TIMEOUT: "no answer in time: not confirmed",
    Answer.INTERRUPT: "interrupted: not confirmed",
}


class NoTerminal(Exception):
    """The terminal path does not open or is not a terminal: nobody can be asked."""


# --- the text -----------------------------------------------------------------------------------


# Text that looks like the choice of the question: it is shown as ``<y/n>`` so that the question
# is the only ``[y/N]`` on the screen (a script that waits for the prompt is not fooled either).
_CHOICE = re.compile(r"\[\s*y\s*/\s*n\s*\]", re.IGNORECASE)
_BLANKS = re.compile(r"\s+")


def _value(text: object, limit: int = VALUE_LIMIT, empty: str = "(none)") -> str:
    if not isinstance(text, str) or not text:
        return empty
    # Runs of blanks become one space and a quote becomes a marker, so padding cannot fake a
    # line's layout and a quote cannot end the quotes around free text.
    flat = _BLANKS.sub(" ", sanitize_line(text)).replace('"', "<U+0022>")
    clean = sanitize_text(flat, limit=limit)
    return _CHOICE.sub("<y/n>", clean) or empty


def _quoted(text: object, limit: int = VALUE_LIMIT) -> str:
    """Free text shown between quotes, so where it ends is visible."""
    if not isinstance(text, str) or not text:
        return "(none)"
    return '"' + _value(text, limit) + '"'


def _change_line(change: Any) -> str:
    if not isinstance(change, dict):
        return "    (unreadable change)"
    return "    {step}: {field}: {old} -> {new}".format(
        step=_value(change.get("step"), 32, "?"),
        field=_value(change.get("field"), CHANGE_LIMIT, "?"),
        old=_value(change.get("from"), CHANGE_LIMIT),
        new=_value(change.get("to"), CHANGE_LIMIT),
    )


def render_dialog(request: ConfirmRequest) -> str:
    """The dialog text: the facts, then the question as the last line (no final newline)."""
    sources: Sequence[str] = request.setting_sources
    trust = "trusted" if request.reporter_trusted else "NOT trusted"
    lines = [
        f"ticket-work: start {_value(request.key, 64, '?')}",
        f"  title:        {_quoted(request.title, TITLE_LIMIT)}",
        f"  reporter:     {_quoted(request.reporter_display_name)}",
        f"  reporter id:  {_value(request.reporter_account_id)}",
        f"  reporter is:  {trust}",
        f"  repository:   {_value(request.repo)}",
        f"  branch:       {_value(request.branch)}",
        f"  base:         {_value(request.base)}",
        f"  mode:         {_value(request.mode)}",
        f"  sandbox:      {_value(request.sandbox)}",
        "  settings:     " + (", ".join(_value(s, 32) for s in sources[:8]) if sources else "none"),
    ]
    if request.queue_full:
        lines.append("  queue:        full; the job will wait in the queue")
    changes = list(request.changes)
    if changes:
        lines.append("  changes:")
        lines.extend(_change_line(c) for c in changes[:MAX_CHANGES])
        if len(changes) > MAX_CHANGES:
            lines.append(f"  ... and {len(changes) - MAX_CHANGES} more")
    else:
        lines.append("  changes:      none")
    lines.append(QUESTION)
    return "\n".join(lines)


MAX_SYNC_PLANS = 20


@dataclass(frozen=True)
class SyncPlan:
    """One plan of the multi-plan dialog of ``sync``: a status-map rule of one work item. The
    ``title`` and the host text in ``changes`` are untrusted (sanitized when shown)."""

    work_id: str
    key: str
    title: str
    event: str
    changes: Sequence[Mapping[str, Any]] = field(default=())


def render_sync_dialog(plans: Sequence[SyncPlan]) -> str:
    """The text of the dialog a human ``sync`` shows for every due ``confirm: ask`` plan: one
    block per plan (key, quoted title, event, its changes), then the one question as the last
    line (no final newline). Every value is sanitized and cut like the start dialog's, and shown
    after a fixed label on its own line, so ticket text cannot look like the question."""
    lines = [f"ticket-work: sync: {len(plans)} plan(s) need a confirmation"]
    for plan in plans[:MAX_SYNC_PLANS]:
        lines.append(f"  ticket:       {_value(plan.key, 64, '?')}")
        lines.append(f"    title:      {_quoted(plan.title, TITLE_LIMIT)}")
        lines.append(f"    event:      {_value(plan.event, 32, '?')}")
        changes = list(plan.changes)
        if changes:
            lines.append("    changes:")
            lines.extend("  " + _change_line(c) for c in changes[:MAX_CHANGES])
            if len(changes) > MAX_CHANGES:
                lines.append(f"      ... and {len(changes) - MAX_CHANGES} more")
        else:
            lines.append("    changes:    none")
    if len(plans) > MAX_SYNC_PLANS:
        lines.append(
            f"  ... and {len(plans) - MAX_SYNC_PLANS} more plan(s): a yes does not apply them, "
            "they become pending confirmations"
        )
    lines.append(QUESTION)
    return "\n".join(lines)


# --- the terminal -------------------------------------------------------------------------------


def _write_all(fd: int, text: str) -> None:
    data = text.encode("utf-8", "replace")
    while data:
        data = data[os.write(fd, data) :]


def _read_line(fd: int, deadline: float) -> Answer | bytes:
    """One whole line (without its newline), or why there is none."""
    buf = b""
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return Answer.TIMEOUT
        try:
            ready, _, _ = select.select([fd], [], [], remaining)
            if not ready:
                return Answer.TIMEOUT
            chunk = os.read(fd, MAX_ANSWER_BYTES)
        except KeyboardInterrupt:
            return Answer.INTERRUPT
        except OSError:  # a hangup (EIO) or a closed terminal
            return Answer.EOF
        if not chunk:
            return Answer.EOF
        buf += chunk
        if b"\n" in buf:
            return buf.split(b"\n", 1)[0]
        if len(buf) >= MAX_ANSWER_BYTES:
            return b"\0"  # too long to be an answer: a no


def ask_on_terminal(
    text: str, path: str = REAL_TTY_PATH, *, timeout: float = TIMEOUT_SECONDS
) -> Answer:
    """Show ``text`` on the terminal at ``path`` and read the answer from it.

    Raises ``NoTerminal`` before anything is written when ``path`` does not open or is not a
    terminal. Input typed before the question is dropped, and what is left after the answer too.
    An interrupt anywhere in the dialog is ``INTERRUPT`` and a hangup signal (which unwinds as
    ``SystemExit``) is ``EOF``: both are a no, and the terminal is always closed."""
    try:
        return _ask(text, path, timeout)
    except KeyboardInterrupt:
        return Answer.INTERRUPT
    except SystemExit:
        return Answer.EOF


def _ask(text: str, path: str, timeout: float) -> Answer:
    try:
        fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_CLOEXEC | os.O_NONBLOCK)
    except OSError as exc:
        raise NoTerminal(str(exc)) from exc
    try:
        if not os.isatty(fd):
            raise NoTerminal("not a terminal")
        os.set_blocking(fd, True)
        deadline = time.monotonic() + timeout
        try:
            termios.tcflush(fd, termios.TCIFLUSH)
            _write_all(fd, "\n" + text)
        except (OSError, termios.error):
            return Answer.EOF
        line = _read_line(fd, deadline)
        try:
            termios.tcflush(fd, termios.TCIFLUSH)
            if isinstance(line, Answer):
                _write_all(fd, "\n" + NOTES[line] + "\n")
        except (OSError, termios.error):
            pass
        if isinstance(line, Answer):
            return line
        words = line.decode("utf-8", "replace").strip().lower()
        return Answer.YES if words in ("y", "yes") else Answer.NO
    finally:
        os.close(fd)


class TtyConfirmation:
    """The real ``ConfirmationPolicy``: the matrix, and the dialog for row 7."""

    def __init__(self, tty_path: str | None = None, timeout: float | None = None) -> None:
        self.tty_path = tty_path
        self.timeout = timeout

    def decide(self, request: ConfirmRequest) -> Verdict:
        row = matrix_row(request)
        if row in (1, 3, 4, 6):
            return Verdict.PROCEED
        if row != 7:  # rows 5 and 8
            return Verdict.PENDING
        return self._ask(render_dialog(request))

    def decide_sync(self, plans: Sequence[SyncPlan]) -> Verdict:
        """One dialog for every plan a human ``sync`` has to confirm (matrix row 7 for each): a
        yes applies the plans shown (the caller makes the ones beyond ``MAX_SYNC_PLANS`` pending
        records), a no (or an interrupt, a hangup, the timeout) none; when nobody can be asked
        (no usable terminal) every plan becomes a pending record."""
        return self._ask(render_sync_dialog(plans))

    def _ask(self, text: str) -> Verdict:
        path = self.tty_path if self.tty_path is not None else TTY_PATH
        timeout = self.timeout if self.timeout is not None else TIMEOUT_SECONDS
        try:
            answer = ask_on_terminal(text, path, timeout=timeout)
        except NoTerminal:
            return Verdict.PENDING
        return Verdict.PROCEED if answer is Answer.YES else Verdict.DECLINED
