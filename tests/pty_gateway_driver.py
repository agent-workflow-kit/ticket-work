"""The program the pty tests of ``Gateway.run_terminal`` run on a pseudo-terminal (no Textual).

It does what ``browse`` does around a terminal child, without a screen: the signal handlers of
``browse.interrupt.Interrupt`` are installed, the child (``tests/pty_child.py``) runs through the
gateway's terminal entry with ``pending_signal`` polling those handlers, and a JSON report of what
the driver saw is written (its own process group and session, the terminal attributes before and
after, what was left of the typeahead, the dispositions of ``SIGTTOU`` and ``SIGTTIN``, how many
children were started, the gateway's answer). Its exit code is 128 plus the signal when one ended
the run, as ``browse`` does.

Switches (environment):

- ``PTY_DRIVER_HOLD``: wait for a byte on this FIFO before the start (typeahead tests)
- ``PTY_DRIVER_PRESIGNAL``: a signal number recorded before the start
- ``PTY_DRIVER_GROUP``: a file that gets the pid (and so the group id) of the child at its start
- ``PTY_DRIVER_GRACE``: the grace of a stopped group, in seconds (default 0.5)
- ``PTY_DRIVER_IGNORE_HUP``: SIGHUP does nothing in the driver, so only the gateway's own look at
  the terminal can notice a hangup
- ``PTY_DRIVER_RAISE``: ``pending_signal`` raises once the child has reported
- ``PTY_DRIVER_THREAD``: run off the main thread; the first ``SIGTTOU`` handler change waits until
  the child has reported, leaves the terminal raw (as a failing start may leave it) and then fails,
  as it does there (a start failure after the child ran)
"""

from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import sys
import termios
import threading
import time
import tty
from pathlib import Path
from typing import Any

from ticket_work import gateway as gateway_module
from ticket_work.browse.interrupt import Interrupt
from ticket_work.gateway import Gateway, GatewayError, TerminalRun

popen_calls: list[int] = []
_RealPopen = subprocess.Popen


class CountingPopen(_RealPopen):  # type: ignore[type-arg]
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        popen_calls.append(1)
        super().__init__(*args, **kwargs)
        group = os.environ.get("PTY_DRIVER_GROUP")
        if group:  # the pid of the child, written at once, so a test can clean up its group
            Path(group).write_text(str(self.pid), encoding="utf-8")


def disposition(signum: int) -> str:
    handler = signal.getsignal(signum)
    if handler == signal.SIG_IGN:
        return "SIG_IGN"
    return "SIG_DFL" if handler == signal.SIG_DFL else "handler"


def safe(call: Any) -> Any:
    try:
        return call()
    except (OSError, termios.error):
        return None


def wait_for_file(path: Path, seconds: float = 30.0) -> None:
    deadline = time.monotonic() + seconds
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.02)


def main() -> int:
    child = str(Path(__file__).with_name("pty_child.py"))
    child_report = Path(os.environ["PTY_CHILD_REPORT"])
    report = Path(os.environ["PTY_DRIVER_REPORT"])
    interrupt = Interrupt()
    gateway = Gateway(stop_grace=float(os.environ.get("PTY_DRIVER_GRACE", "0.5")))
    gateway_module.subprocess.Popen = CountingPopen  # type: ignore[misc]
    before = termios.tcgetattr(0)
    ttou_before = disposition(signal.SIGTTOU)
    ttin_before = disposition(signal.SIGTTIN)
    hold = os.environ.get("PTY_DRIVER_HOLD")
    if hold:  # the test types ahead now, then releases the start
        os.write(1, b"DRIVER-HOLD\r\n")
        with open(hold, "rb", buffering=0) as handle:
            handle.read(1)
    os.write(1, b"DRIVER-READY\r\n")
    if os.environ.get("PTY_DRIVER_PRESIGNAL"):  # a signal that came before the start
        interrupt.received = int(os.environ["PTY_DRIVER_PRESIGNAL"])

    def pending() -> int | None:
        if os.environ.get("PTY_DRIVER_RAISE") and child_report.exists():
            raise RuntimeError("pending_signal failed")
        return interrupt.pending()

    outcome: dict[str, Any] = {}

    def run_it() -> None:
        try:
            run: TerminalRun = gateway.run_terminal(
                [sys.executable, child, *sys.argv[1:]],
                env=dict(os.environ),
                label="sync",
                notice="NOTICE-LINE",
                pending_signal=pending,
            )
            outcome["run"] = run
        except (RuntimeError, GatewayError) as exc:
            outcome["raised"] = f"{type(exc).__name__}: {exc}"

    with interrupt.installed():
        if os.environ.get("PTY_DRIVER_IGNORE_HUP"):
            signal.signal(signal.SIGHUP, lambda *_: None)
        with interrupt.child_running():
            if os.environ.get("PTY_DRIVER_THREAD"):
                real_signal = signal.signal

                def failing(signum: int, handler: Any) -> Any:
                    if signum == signal.SIGTTOU and threading.current_thread() is not (
                        threading.main_thread()
                    ):
                        wait_for_file(child_report)  # the child has run
                        tty.setraw(0)  # the terminal is not as the snapshot was
                        raise ValueError("signal only works in main thread")
                    return real_signal(signum, handler)

                signal.signal = failing  # type: ignore[assignment]
                worker = threading.Thread(target=run_it)
                worker.start()
                worker.join()
                signal.signal = real_signal
            else:
                run_it()
    run = outcome.get("run")
    left = safe(lambda: select.select([0], [], [], 0)[0])  # typeahead that survived the run
    data = {
        "exit_code": None if run is None else run.exit_code,
        "term_signal": None if run is None else run.term_signal,
        "interrupted": None if run is None else run.interrupted,
        "pgid": None if run is None else run.pgid,
        "raised": outcome.get("raised"),
        "my_pgid": os.getpgrp(),
        "my_sid": os.getsid(0),
        "foreground": safe(lambda: os.tcgetpgrp(0) == os.getpgrp()),
        "termios_equal": safe(lambda: before == termios.tcgetattr(0)),
        "typeahead_left": bool(left),
        "sigint_after": str(interrupt.received),
        "ttou_before": ttou_before,
        "ttin_before": ttin_before,
        "ttou_after": disposition(signal.SIGTTOU),
        "ttin_after": disposition(signal.SIGTTIN),
        "popen_calls": len(popen_calls),
    }
    report.write_text(json.dumps(data), encoding="utf-8")
    safe(lambda: os.write(1, b"DRIVER-DONE\r\n"))
    return interrupt.exit_code if interrupt.exit_code is not None else 0


if __name__ == "__main__":
    raise SystemExit(main())
