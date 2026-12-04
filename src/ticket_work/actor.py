"""Actor and terminal resolution (docs/interface.md, Global flags).

The actor is ``--actor`` when given, otherwise ``human:<me.name>`` when stdin and stderr are
terminals and ``/dev/tty`` opens, otherwise ``auto:unknown``. The checks are advisory, like
ticketctl's.
"""

from __future__ import annotations

import os
import sys

AUTO_UNKNOWN = "auto:unknown"


def has_terminal() -> bool:
    """Whether stdin and stderr are terminals and ``/dev/tty`` opens."""
    try:
        if not (sys.stdin.isatty() and sys.stderr.isatty()):
            return False
    except (AttributeError, ValueError, OSError):
        return False
    try:
        fd = os.open("/dev/tty", os.O_RDWR)
    except OSError:
        return False
    os.close(fd)
    return True


def resolve_actor(flag: str | None, me_name: str, *, tty: bool) -> str:
    """The actor of this invocation."""
    if flag is not None:
        return flag
    return f"human:{me_name}" if tty else AUTO_UNKNOWN


def is_human(actor: str) -> bool:
    return actor.startswith("human:")
