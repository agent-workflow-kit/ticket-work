"""Run the screen of ``browse`` and turn its end into the exit code (docs/design/browse-tui.md,
T-2): ``q`` is 0 (and writes the result file when one was asked for); SIGHUP, SIGINT and SIGTERM
are 129, 130 and 143 and print and write nothing; anything unexpected is exit 1 ``internal`` with
one sanitized line, no traceback.
"""

from __future__ import annotations

import sys

from ..sanitize import sanitize_text
from . import result
from .interrupt import Interrupt
from .preflight import Plan


def _internal(message: str) -> int:
    try:
        print(sanitize_text(f"ticket-work: error: internal: {message}"), file=sys.stderr)
    except OSError:
        pass
    return 1


def run(plan: Plan) -> int:
    from .app import BrowseApp  # the one place Textual is imported

    interrupt = Interrupt()
    app = BrowseApp(interrupt, warning=plan.warning)
    try:
        with interrupt.installed():
            app.run(mouse=False)
    except Exception as exc:
        return _internal(f"the screen failed ({type(exc).__name__})")
    if interrupt.exit_code is not None:
        return interrupt.exit_code  # nothing printed, nothing written
    if app.return_code not in (0, None):
        return _internal("the screen ended with an error")
    if plan.result_file is not None:
        try:
            result.write(plan.result_file, "back", [])
        except result.ResultFileError as exc:
            return _internal(f"the result file was not written ({exc})")
    return 0
