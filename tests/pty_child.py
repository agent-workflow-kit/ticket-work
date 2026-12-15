"""A fake terminal child for the pty tests of the terminal gateway entry and of ``browse``.

It stands in for ``python -P -m ticket_work <args>``: the tests plug it in as the gateway's command
for this tool, so the arguments after its own name are the vector ``browse`` built. It is driven
by the environment (``PTY_CHILD_MODE``, ``PTY_CHILD_FIFO``, ``PTY_CHILD_REPORT``,
``PTY_CHILD_ALIVE``) and does the same in every mode first: print ``CHILD-MARKER``, write a JSON
report (its pid, process group, session, whether its group is the terminal's foreground group, the
state of its SIGINT handler, its arguments) and then block on the FIFO until the test writes one
byte to it. Modes:

- ``plain``: exit 0 after the release; ``exit3``: exit 3
- ``dialog``: the real confirmation dialog of ``confirm.py``, answered on the terminal
- ``ignore-term``: ignores SIGTERM
- ``hostile``: prints escape sequences that clear the screen, hide the cursor and turn mouse
  reporting on
- ``stdin``: reports what input reaches it
- ``scramble``: leaves the terminal raw
- ``stop-self``: stops itself with SIGTSTP once, before the marker
- ``killed``: kills itself with SIGKILL after the release
- ``straggler``: leaves a grandchild of its group that ignores SIGTERM, then exits
- ``ignore-hup``: ignores SIGHUP
- ``trap-term``: on SIGTERM writes the file named by ``PTY_CHILD_TERMFILE`` and exits 0 at once
- ``xoff``: reads one line from the terminal (the test types Ctrl-S before it) and exits 0
"""

from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import sys
import tty
from pathlib import Path

GRANDCHILD = (
    "import os, signal, sys, time\n"
    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
    "fd = os.open(sys.argv[1], os.O_WRONLY)\n"  # blocks until the test holds the read end
    "os.write(fd, b'x')\n"
    "while True:\n"
    "    time.sleep(1)\n"
)


def handler_name(signum: int) -> str:
    handler = signal.getsignal(signum)
    if handler == signal.SIG_IGN:
        return "SIG_IGN"
    if handler == signal.SIG_DFL:
        return "SIG_DFL"
    return "default_int_handler" if handler is signal.default_int_handler else "handler"


def write(text: str) -> None:
    os.write(1, text.encode())


def main() -> int:
    mode = os.environ.get("PTY_CHILD_MODE", "plain")
    fifo = os.environ["PTY_CHILD_FIFO"]
    report = Path(os.environ["PTY_CHILD_REPORT"])
    if mode == "stop-self":
        os.kill(os.getpid(), signal.SIGTSTP)  # continued by the gateway; the marker comes after
    if mode == "ignore-term":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if mode == "ignore-hup":
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
    if mode == "trap-term":
        term_file = Path(os.environ["PTY_CHILD_TERMFILE"])

        def on_term(signum: int, frame: object) -> None:
            term_file.write_text("got SIGTERM", encoding="utf-8")
            os._exit(0)

        signal.signal(signal.SIGTERM, on_term)
    if mode == "scramble":
        tty.setraw(0)
    if mode == "straggler":
        subprocess.Popen(  # same group, same session: not detached
            [sys.executable, "-c", GRANDCHILD, os.environ["PTY_CHILD_ALIVE"]], close_fds=True
        )
    try:
        foreground = os.tcgetpgrp(0) == os.getpgrp()
    except OSError:
        foreground = None
    data = {
        "pid": os.getpid(),
        "ppid": os.getppid(),
        "pgid": os.getpgrp(),
        "sid": os.getsid(0),
        "foreground": foreground,
        "sigint": handler_name(signal.SIGINT),
        "sigterm": handler_name(signal.SIGTERM),
        "sighup": handler_name(signal.SIGHUP),
        "sigttou": handler_name(signal.SIGTTOU),
        "sigttin": handler_name(signal.SIGTTIN),
        "argv": sys.argv[1:],
    }
    report.write_text(json.dumps(data), encoding="utf-8")
    write("CHILD-MARKER\r\n" if mode != "scramble" else "CHILD-MARKER\n")
    if mode == "hostile":  # the child owns the terminal: none of this is sanitized by the browse
        write("\x1b[31mHOSTILE\x1b[0m\x1b]0;evil title\x07\x1b[2J\x1b[3J\x1b[?25l\x1b[?1000h\r\n")
    if mode == "stdin":  # what typed-ahead input reaches the child (nothing, after the flush)
        ready, _, _ = select.select([0], [], [], 0.5)
        data["stdin"] = os.read(0, 256).decode("utf-8", "replace") if ready else ""
        report.write_text(json.dumps(data), encoding="utf-8")
        return 0
    if mode == "xoff":  # the test types Ctrl-S and then a line: the line arrives after the stop
        data["line"] = os.read(0, 256).decode("utf-8", "replace")
        report.write_text(json.dumps(data), encoding="utf-8")
        return 0
    if mode == "dialog":
        from ticket_work import confirm

        answer = confirm.ask_on_terminal("CHILD-QUESTION Proceed? [y/N] ")
        write(f"CHILD-ANSWER-{answer.value}\n")
        data["answer"] = answer.value
        report.write_text(json.dumps(data), encoding="utf-8")
    else:
        with open(fifo, "rb", buffering=0) as handle:  # blocks until the test releases it
            handle.read(1)
    if mode == "exit3":
        return 3
    if mode == "killed":
        os.kill(os.getpid(), signal.SIGKILL)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
