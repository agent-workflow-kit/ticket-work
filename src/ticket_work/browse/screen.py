"""Run the screen of ``browse`` and turn its end into the exit code (docs/design/browse-tui.md,
T-2): ``q`` is 0 (and writes the result file when one was asked for); SIGHUP, SIGINT and SIGTERM
are 129, 130 and 143 and print and write nothing; anything unexpected is exit 1 ``internal`` with
one sanitized line, no traceback.
"""

from __future__ import annotations

import contextlib
import os
import signal
import sys
from collections.abc import Iterator

from . import result
from .interrupt import SIGNALS, Interrupt
from .preflight import Plan


def _fail(message: str, reason: str | None = None) -> int:
    """Exit 1 ``internal`` as one sanitized line, through the formatter every command uses."""
    from ..cli import EXIT_INTERNAL
    from ..cli import _fail as fail

    return fail(EXIT_INTERNAL, "internal", message, reason=reason, details=None, as_json=False)


@contextlib.contextmanager
def _stderr_on_the_terminal() -> Iterator[None]:
    """Textual draws to descriptor 2 (``sys.__stderr__``). With stderr redirected the screen would
    stay blank and the escape codes would land in the redirect, so the terminal on stdout (checked
    by the preflight) is put over descriptor 2 for the screen's lifetime and the original comes
    back before any error line or result is written."""
    try:
        if not os.isatty(1):
            yield
            return
        saved = os.dup(2)
    except OSError:  # descriptor 2 is closed: nothing to protect
        yield
        return
    try:
        sys.stderr.flush()
    except (OSError, ValueError):
        pass
    try:
        os.dup2(1, 2)
        yield
    finally:
        os.dup2(saved, 2)
        os.close(saved)


@contextlib.contextmanager
def _signals_blocked() -> Iterator[None]:
    """Hold SIGHUP, SIGINT and SIGTERM back while the result file is written, so the default
    action cannot kill the process between the temporary file and the rename; a signal that came
    meanwhile acts as soon as the file is complete."""
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, SIGNALS)
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


@contextlib.contextmanager
def _without_terminal_size_variables() -> Iterator[None]:
    """``COLUMNS`` and ``LINES`` override the terminal's size in Textual; absurd values hang the
    screen, so the app asks the terminal instead."""
    saved = {name: os.environ.pop(name) for name in ("COLUMNS", "LINES") if name in os.environ}
    try:
        yield
    finally:
        os.environ.update(saved)


def run(plan: Plan) -> int:
    from .app import BrowseApp  # the one place Textual is imported

    interrupt = Interrupt()
    try:
        with _stderr_on_the_terminal(), _without_terminal_size_variables():
            app = BrowseApp(interrupt, warning=plan.warning)  # Textual reads the variables here
            with interrupt.installed():
                app.run(mouse=False)
    except Exception as exc:
        return _fail(f"the screen failed ({type(exc).__name__})")
    if interrupt.exit_code is not None:
        return interrupt.exit_code  # nothing printed, nothing written
    if app.return_code not in (0, None):
        return _fail("the screen ended with an error")
    if plan.result_file is not None:
        try:
            with _signals_blocked():
                result.write(plan.result_file, "back", [])
        except result.ResultFileError as exc:
            return _fail(f"the result file was not written ({exc})", reason="result_file")
    return 0
