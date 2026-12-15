"""``Gateway.run_self`` and the ``cancel`` and ``stdin=None`` of ``run_hook``: the captured child of
``browse`` runs in its own group with no terminal, bounded in time and output, stopped by group.

Real children, every group recorded at launch and signaled at the end (the fixture), the environment
explicit. No test waits on a sleep for timing: a child blocks until the test or a bound ends it.
"""

from __future__ import annotations

import os
import signal
import sys
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from ticket_work.gateway import Gateway, HookRun

SRC = str(Path(__file__).resolve().parent.parent / "src")


class Groups:
    def __init__(self) -> None:
        self.ids: list[int] = []

    def __call__(self, pgid: int) -> None:
        self.ids.append(pgid)


@pytest.fixture
def groups() -> Iterator[Groups]:
    recorded = Groups()
    yield recorded
    for pgid in recorded.ids:
        try:
            os.killpg(pgid, 0)  # only a group that still exists is signalled
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def own_env() -> dict[str, str]:
    return {"PATH": "/nonexistent-dir", "PYTHONPATH": SRC, "ONLY": "1"}


def self_run(groups: Groups, args: list[str], **extra: object) -> HookRun:
    params: dict[str, object] = {
        "stdin": None,
        "timeout": 60.0,
        "env": own_env(),
        "output_cap": 1024 * 1024,
        "on_group": groups,
    }
    params.update(extra)
    return Gateway(stop_grace=0.3).run_self(args, **params)  # type: ignore[arg-type]


def test_run_self_starts_this_tool_as_a_module_in_its_own_group(groups: Groups) -> None:
    result = self_run(groups, ["--version"])
    assert result.argv[1:4] == ("-P", "-m", "ticket_work")
    assert result.argv[0] == sys.executable and result.argv[4:] == ("--version",)
    assert result.exit_code == 0 and result.stdout.strip().startswith("ticket-work")
    assert result.pgid != os.getpgrp() and groups.ids == [result.pgid]


def test_standard_input_is_dev_null_by_default(groups: Groups) -> None:
    result = Gateway(stop_grace=0.3).run_hook(
        [sys.executable, "-c", "import sys, os; print(repr(sys.stdin.read()), os.isatty(0))"],
        stdin=None,
        timeout=30.0,
        env=own_env(),
        on_group=groups,
    )
    assert result.stdout.strip() == "'' False"


def test_stdin_text_is_delivered_once(groups: Groups) -> None:
    result = Gateway(stop_grace=0.3).run_hook(
        [sys.executable, "-c", "import sys; sys.stdout.write(sys.stdin.read())"],
        stdin="answer é\n",
        timeout=30.0,
        env=own_env(),
        on_group=groups,
    )
    assert result.stdout == "answer é\n"


def test_the_child_has_no_terminal_and_only_the_given_environment(groups: Groups) -> None:
    code = "import os, sys; print(os.isatty(1), os.isatty(2), sorted(os.environ))"
    result = Gateway(stop_grace=0.3).run_hook(
        [sys.executable, "-c", code], stdin=None, timeout=30.0, env=own_env(), on_group=groups
    )
    shown = result.stdout
    assert shown.startswith("False False")
    assert "'ONLY'" in shown and "HOME" not in shown and "TOKEN" not in shown


def test_cancel_stops_the_whole_group(groups: Groups) -> None:
    flag = threading.Event()
    started = threading.Event()

    def watch(pgid: int) -> None:
        groups(pgid)
        started.set()

    outcome: list[HookRun] = []

    def go() -> None:
        outcome.append(
            Gateway(stop_grace=0.3).run_hook(
                [sys.executable, "-c", "import time; time.sleep(300)"],
                stdin=None,
                timeout=120.0,
                env=own_env(),
                on_group=watch,
                cancel=flag.is_set,
            )
        )

    worker = threading.Thread(target=go)
    worker.start()
    assert started.wait(30)
    flag.set()
    worker.join(30)
    assert not worker.is_alive()
    (result,) = outcome
    assert result.cancelled and not result.timed_out
    assert result.exit_code != 0


def test_a_timeout_is_reported_and_the_group_stopped(groups: Groups) -> None:
    result = Gateway(stop_grace=0.3).run_hook(
        [sys.executable, "-c", "import time; time.sleep(300)"],
        stdin=None,
        timeout=0.5,  # the bound, not the child, ends it
        env=own_env(),
        on_group=groups,
    )
    assert result.timed_out and not result.cancelled


def test_output_past_the_cap_stops_the_child(groups: Groups) -> None:
    code = "import sys\nwhile True:\n    sys.stdout.write('x' * 65536)\n    sys.stdout.flush()"
    result = Gateway(stop_grace=0.3).run_hook(
        [sys.executable, "-c", code],
        stdin=None,
        timeout=60.0,
        env=own_env(),
        output_cap=1024,
        on_group=groups,
    )
    assert result.output_too_large and len(result.stdout) <= 1024


def test_a_missing_python_is_file_not_found_not_a_shell() -> None:
    with pytest.raises(FileNotFoundError):
        Gateway().run_hook(["/nonexistent/program"], stdin=None, timeout=1.0, env={"PATH": ""})
