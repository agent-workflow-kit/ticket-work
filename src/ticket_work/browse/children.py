"""The runner of the captured actions of ``browse``: it hands a vector built by ``actions.py``
to the gateway entry that starts this tool as a captured child and turns what comes back into
an ``Outcome`` (docs/design/browse-tui.md, A-1, A-5).

No process code lives here (BT-10, ``tests/test_boundary.py``): the gateway starts the child in its
own process group and session with no terminal, standard input ``/dev/null`` (or the answer of
``U``), the whole environment given explicitly, at most 120 seconds and 1 MiB per stream, and stops
exactly that group on a bound or a cancel. A runner is a plain callable, so the tests of the screen
plug a fake in at the same place.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Protocol

from ..gateway import Gateway, GatewayError
from .actions import CHILD_SECONDS, OUTPUT_CAP, Outcome, TerminalOutcome


class Runner(Protocol):
    def __call__(
        self, args: Sequence[str], stdin: str | None, cancelled: Callable[[], bool]
    ) -> Outcome: ...


class TerminalRunner(Protocol):
    """Runs one terminal child (A-4): the arguments, the fixed word of the pause line, the notice
    line and the poll for a signal that reached the browse meanwhile."""

    def __call__(
        self,
        args: Sequence[str],
        label: str,
        notice: str,
        pending_signal: Callable[[], int | None],
    ) -> TerminalOutcome: ...


def gateway_runner(
    gateway: Gateway,
    env: Mapping[str, str],
    *,
    timeout: float = CHILD_SECONDS,
    output_cap: int = OUTPUT_CAP,
) -> Runner:
    """A runner over the gateway. ``env`` is the whole environment of every child, fixed when the
    runner is made; nothing from a row ever goes into it."""
    fixed = dict(env)

    def run(args: Sequence[str], stdin: str | None, cancelled: Callable[[], bool]) -> Outcome:
        try:
            ran = gateway.run_self(
                args,
                stdin=stdin,
                timeout=timeout,
                env=fixed,
                output_cap=output_cap,
                cancel=cancelled,
            )
        except (FileNotFoundError, PermissionError, NotADirectoryError, GatewayError) as exc:
            return Outcome(None, "", "", start_error=type(exc).__name__)
        except OSError as exc:  # a spawn failure of any other kind: never a crash of the screen
            return Outcome(None, "", "", start_error=type(exc).__name__)
        if ran.timed_out or ran.output_too_large or ran.cancelled:
            return Outcome(
                None,
                "",
                "",
                timed_out=ran.timed_out,
                too_large=ran.output_too_large,
                cancelled=ran.cancelled,
            )
        return Outcome(ran.exit_code, ran.stdout, ran.stderr)

    return run


def gateway_terminal_runner(gateway: Gateway, env: Mapping[str, str]) -> TerminalRunner:
    """A terminal runner over the gateway's terminal entry (the second entry that starts this tool;
    ``run_self`` is the captured one). ``env`` is the whole environment of every child."""
    fixed = dict(env)

    def run(
        args: Sequence[str],
        label: str,
        notice: str,
        pending_signal: Callable[[], int | None],
    ) -> TerminalOutcome:
        try:
            ran = gateway.run_self_terminal(
                args, env=fixed, label=label, notice=notice, pending_signal=pending_signal
            )
        except (FileNotFoundError, PermissionError, NotADirectoryError, GatewayError) as exc:
            return TerminalOutcome(None, start_error=type(exc).__name__)
        except Exception as exc:  # anything else: the screen is suspended here, so never raise
            return TerminalOutcome(None, start_error=type(exc).__name__)
        return TerminalOutcome(ran.exit_code, ran.term_signal, ran.interrupted)

    return run
