"""The program the pty tests of the terminal children of ``browse`` run on a pseudo-terminal.

It is the real ``ticket-work browse`` (``cli.main``) with one change: the gateway that starts the
children runs ``tests/pty_child.py`` where it would run ``python -P -m ticket_work``, so the
arguments after the child's name are exactly the vector ``browse`` built and the child can be made
to print a marker, report its process group and block on a FIFO. The grace of a stopped group is
shortened so a child that ignores SIGTERM costs half a second.
"""

from __future__ import annotations

import sys
from pathlib import Path

from ticket_work import cli
from ticket_work.browse import screen
from ticket_work.gateway import Gateway

CHILD = str(Path(__file__).with_name("pty_child.py"))
_real_run = screen.run


def run(plan: screen.Plan, gateway: Gateway | None = None) -> int:
    return _real_run(plan, Gateway(stop_grace=0.5, self_command=[sys.executable, CHILD]))


screen.run = run

if __name__ == "__main__":
    raise SystemExit(cli.main(["browse", *sys.argv[1:]]))
