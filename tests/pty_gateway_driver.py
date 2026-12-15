"""The program the pty tests of ``Gateway.run_terminal`` run on a pseudo-terminal (no Textual).

It does what ``browse`` does around a terminal child, without a screen: the signal handlers of
``browse.interrupt.Interrupt`` are installed, the child (``tests/pty_child.py``) runs through the
gateway's terminal entry with ``pending_signal`` polling those handlers, and a JSON report of what
the driver saw is written (its own process group and session, the terminal attributes before and
after, what was left of the typeahead, the gateway's answer). Its exit code is 128 plus the signal
when one ended the run, as ``browse`` does.
"""

from __future__ import annotations

import json
import os
import select
import sys
import termios
from pathlib import Path

from ticket_work.browse.interrupt import Interrupt
from ticket_work.gateway import Gateway


def main() -> int:
    child = str(Path(__file__).with_name("pty_child.py"))
    report = Path(os.environ["PTY_DRIVER_REPORT"])
    interrupt = Interrupt()
    gateway = Gateway(stop_grace=float(os.environ.get("PTY_DRIVER_GRACE", "0.5")))
    before = termios.tcgetattr(0)
    hold = os.environ.get("PTY_DRIVER_HOLD")
    if hold:  # the test types ahead now, then releases the start
        os.write(1, b"DRIVER-HOLD\r\n")
        with open(hold, "rb", buffering=0) as handle:
            handle.read(1)
    os.write(1, b"DRIVER-READY\r\n")
    if os.environ.get("PTY_DRIVER_PRESIGNAL"):  # a signal that came before the start
        interrupt.received = int(os.environ["PTY_DRIVER_PRESIGNAL"])
    with interrupt.installed():
        with interrupt.child_running():
            run = gateway.run_terminal(
                [sys.executable, child, *sys.argv[1:]],
                env=dict(os.environ),
                label="sync",
                notice="NOTICE-LINE",
                pending_signal=interrupt.pending,
            )
    after = termios.tcgetattr(0)
    left, _, _ = select.select([0], [], [], 0)  # typeahead that survived the run
    data = {
        "exit_code": run.exit_code,
        "term_signal": run.term_signal,
        "interrupted": run.interrupted,
        "pgid": run.pgid,
        "my_pgid": os.getpgrp(),
        "my_sid": os.getsid(0),
        "foreground": os.tcgetpgrp(0) == os.getpgrp(),
        "termios_equal": before == after,
        "typeahead_left": bool(left),
        "sigint_after": str(interrupt.received),
    }
    report.write_text(json.dumps(data), encoding="utf-8")
    os.write(1, b"DRIVER-DONE\r\n")
    return interrupt.exit_code if interrupt.exit_code is not None else 0


if __name__ == "__main__":
    raise SystemExit(main())
