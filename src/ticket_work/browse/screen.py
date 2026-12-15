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
from datetime import UTC, datetime

from .. import query
from ..gateway import Gateway
from ..sanitize import sanitize_text
from ..statedir import StateError, state_dir_path
from . import actions, children, reads, refresh, result, source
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


def _read(plan: Plan) -> tuple[source.Snapshot, str | None, str | None, query.Query | None]:
    """The first read (the read path of ``list``, with the preflight's query, and the lookup of
    ``--focus``), the status warning and the focus the screen is left to apply. A query that costs
    too much on the stored rows is shown, not fatal: the screen opens on the rows with no query, and
    ``--focus``, which that read never looked up, is dropped with a word about it. The query is
    returned too: None when it was not applied."""
    try:
        snapshot = source.read_snapshot(plan.context, plan.query, focus=plan.focus)
        return snapshot, plan.warning, plan.focus, plan.query
    except query.QueryError as exc:
        message = f"the query was not applied: {exc}"
        if plan.focus is not None:
            message += "; --focus not applied: query failed"
        # the rows are still read, with no query: the screen opens on them and the query is not in
        # force (so the panel does not offer one that is not)
        snapshot = source.read_snapshot(plan.context, None)
        return snapshot, sanitize_text(message), None, None


def _report_stuck_reads() -> None:
    """One line, after the terminal is restored: a read thread that did not end in time."""
    with contextlib.suppress(OSError, ValueError):
        sys.stderr.write(
            f"ticket-work: warning: a read did not end within {reads.JOIN_SECONDS:g} seconds "
            "and was left running\n"
        )
        sys.stderr.flush()


def run(plan: Plan, gateway: Gateway | None = None) -> int:
    """Run the screen; a read thread that does not end is reported after it is closed. ``gateway``
    starts the children (tests plug a gateway with another command for this tool in here)."""
    stuck: list[bool] = []
    code = _run(plan, stuck, gateway or Gateway())
    if stuck:
        _report_stuck_reads()
    return code


def _run(plan: Plan, stuck: list[bool], gateway: Gateway) -> int:
    from .app import BrowseApp  # the one place Textual is imported

    interrupt = Interrupt()
    try:
        snapshot, warning, focus, parsed = _read(plan)
        settings = source.Settings()
        directory = state_dir_path()
        with _stderr_on_the_terminal(), _without_terminal_size_variables():
            app = BrowseApp(  # Textual reads the size variables here
                interrupt,
                warning=warning,
                snapshot=snapshot,
                now=datetime.now(UTC),
                query_text=plan.query_text if parsed is not None else None,
                parsed=parsed,
                settings=settings,
                has_result_file=plan.result_file is not None,
                focus=focus,
                # no query here: the screen evaluates it over the rows in memory (so a query typed
                # in the panel needs no read), and ``a`` is read from the settings
                reader=lambda: source.read_snapshot(
                    plan.context, None, all_items=settings.all_items
                ),
                detail_reader=lambda work_id: source.read_detail(plan.context, work_id),
                refresh_seconds=plan.refresh_seconds,
                stat=lambda: refresh.stat_signature(directory),
                # the actions: the actor the preflight resolved goes to every child (BT-17), and
                # the children get this process's own environment, as a shell would pass it
                forward=actions.Forward(
                    actor=plan.actor,
                    config_path=plan.config_path,
                    decision_ids=tuple(plan.decision_ids),
                    verbose=plan.verbose,
                    quiet=plan.quiet,
                ),
                runner=children.gateway_runner(gateway, dict(os.environ)),
                terminal=children.gateway_terminal_runner(gateway, dict(os.environ)),
            )
            try:
                with interrupt.installed():
                    app.run(mouse=False)
            finally:
                if not app.shutdown_reads():  # every exit path joins the worker
                    stuck.append(True)
    except StateError:
        raise  # the start-up exits of the table (12 schema_newer, ...), as for ``list``
    except Exception as exc:
        return _fail(f"the screen failed ({type(exc).__name__})")
    if interrupt.exit_code is not None:
        return interrupt.exit_code  # nothing printed, nothing written
    if app.return_code not in (0, None):
        return _fail("the screen ended with an error")
    if plan.result_file is not None:
        outcome = app.outcome
        intent, selected = ("back", []) if outcome is None else (outcome.intent, outcome.selected)
        try:
            with _signals_blocked():
                result.write(plan.result_file, intent, list(selected))
        except result.ResultFileError as exc:
            return _fail(f"the result file was not written ({exc})", reason="result_file")
    return 0
