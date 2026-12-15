"""``Gateway.run_terminal``, the terminal entry of the gateway (docs/design/browse-tui.md, A-4),
on a real pseudo-terminal. No Textual: the driver (``tests/pty_gateway_driver.py``) does around the
child what ``browse`` does, and the child (``tests/pty_child.py``) prints a marker, reports its
process group, session, foreground state and SIGINT handler, and blocks on a FIFO the test
releases.

Every wait is on terminal output or on the exit of the one process the harness started, and is
bounded; nothing sleeps for timing. Only that process (and, through it, its child's group) is
signaled, and a group that a failed test left behind is stopped by pid from the child's own report.
"""

from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("pty")

from tests.helpers import ROOT, isolated_env  # noqa: E402
from tests.ptyharness import PtySession  # noqa: E402

DRIVER = str(Path(__file__).with_name("pty_gateway_driver.py"))
PAUSE = b"press enter to return"


class Rig:
    """One run of the driver on a pty with its FIFOs and report files."""

    def __init__(
        self, root: Path, mode: str, *, extra: dict[str, str] | None = None, hold: bool = False
    ) -> None:
        self.root = root
        self.fifo = root / "release"
        self.alive = root / "alive"
        self.hold = root / "hold"
        self.child_report = root / "child.json"
        self.driver_report = root / "driver.json"
        for fifo in (self.fifo, self.alive, self.hold):
            os.mkfifo(fifo)
        # the test's own ends of the FIFOs: read-write, so no open ever blocks and no end of file
        # is seen by the child while the test lives
        self.release_end = os.open(self.fifo, os.O_RDWR | os.O_NONBLOCK)
        self.hold_end = os.open(self.hold, os.O_RDWR | os.O_NONBLOCK)
        self.alive_end = os.open(self.alive, os.O_RDONLY | os.O_NONBLOCK)
        env = {
            "PTY_CHILD_MODE": mode,
            "PTY_CHILD_FIFO": str(self.fifo),
            "PTY_CHILD_ALIVE": str(self.alive),
            "PTY_CHILD_REPORT": str(self.child_report),
            "PTY_DRIVER_REPORT": str(self.driver_report),
            **({"PTY_DRIVER_HOLD": str(self.hold)} if hold else {}),
            **(extra or {}),
        }
        self.session = PtySession([], root, python_args=[DRIVER], extra_env=env)

    def release_hold(self) -> None:
        os.write(self.hold_end, b"x")

    def release_child(self) -> None:
        os.write(self.release_end, b"x")

    def child(self) -> dict[str, Any]:
        return json.loads(self.child_report.read_text(encoding="utf-8"))

    def driver(self) -> dict[str, Any]:
        return json.loads(self.driver_report.read_text(encoding="utf-8"))

    def grandchild_alive(self, timeout: float = 30.0) -> None:
        """Wait until the grandchild of mode ``straggler`` reported that it is up."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            ready, _, _ = select.select([self.alive_end], [], [], 0.2)
            if ready and os.read(self.alive_end, 1) == b"x":
                return
        raise AssertionError("the grandchild never reported")

    def grandchild_gone(self) -> bool:
        """End of file on the FIFO: every writer, the grandchild, is gone. (While it lives a read
        would block, so the poll is non-blocking: ``BlockingIOError`` is alive.)"""
        try:
            return os.read(self.alive_end, 1) == b""
        except BlockingIOError:
            return False

    def cleanup(self) -> None:
        if self.child_report.exists():
            try:  # a failed test: the group of the child is left only when the driver was killed
                pgid = self.child()["pgid"]
                os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, KeyError, ValueError):
                pass
        self.session.cleanup()
        for fd in (self.release_end, self.hold_end, self.alive_end):
            try:
                os.close(fd)
            except OSError:
                pass


@pytest.fixture
def rigs(tmp_path: Path) -> Iterator[list[Rig]]:
    made: list[Rig] = []
    yield made
    for rig in made:
        rig.cleanup()


def rig_for(
    rigs: list[Rig], tmp_path: Path, mode: str = "plain", **extra: str
) -> tuple[Rig, PtySession]:
    folder = tmp_path / f"rig{len(rigs)}"
    folder.mkdir()
    rig = Rig(folder, mode, extra=extra)
    rigs.append(rig)
    return rig, rig.session


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def test_the_child_has_the_terminal_in_its_own_group_in_the_session(
    rigs: list[Rig], tmp_path: Path
) -> None:
    rig, session = rig_for(rigs, tmp_path)
    session.read_until(b"CHILD-MARKER")
    assert session.output.index(b"NOTICE-LINE") < session.output.index(b"CHILD-MARKER")
    child = rig.child()
    assert child["foreground"] is True  # its group is the terminal's foreground group
    assert child["sigint"] != "SIG_IGN"  # a no-op handler of the browse is never inherited
    assert child["sigterm"] != "SIG_IGN" and child["sighup"] != "SIG_IGN"
    rig.release_child()
    session.read_until(PAUSE)
    assert b"[sync exited 0] press enter to return" in session.output
    session.send(b"\n")
    assert session.wait() == 0
    driver = rig.driver()
    assert child["pgid"] == driver["pgid"] == child["pid"]  # the leader of a group of its own
    assert child["pgid"] != driver["my_pgid"]
    assert child["sid"] == driver["my_sid"]  # the same session, never a new one
    assert driver["foreground"] is True  # the terminal is the driver's again
    assert driver["termios_equal"] is True
    assert driver["exit_code"] == 0 and driver["interrupted"] is None
    assert driver["typeahead_left"] is False
    session.drain()
    assert session.attributes_after() == session.before
    assert not alive(child["pid"])


def test_the_pause_waits_for_enter_and_names_the_exit(rigs: list[Rig], tmp_path: Path) -> None:
    rig, session = rig_for(rigs, tmp_path, "exit3")
    session.read_until(b"CHILD-MARKER")
    rig.release_child()
    session.read_until(b"[sync exited 3] press enter to return")
    assert not rig.driver_report.exists()  # still waiting for the key
    session.send(b"\n")
    assert session.wait() == 0
    assert rig.driver()["exit_code"] == 3


def test_a_child_killed_by_a_signal_is_reported_as_such(rigs: list[Rig], tmp_path: Path) -> None:
    rig, session = rig_for(rigs, tmp_path, "killed")
    session.read_until(b"CHILD-MARKER")
    rig.release_child()
    session.read_until(b"[sync killed by signal 9] press enter to return")
    session.send(b"\n")
    assert session.wait() == 0
    driver = rig.driver()
    assert driver["exit_code"] is None and driver["term_signal"] == 9


def test_a_dialog_of_the_child_works_on_the_handed_over_terminal(
    rigs: list[Rig], tmp_path: Path
) -> None:
    """The child's own question (the real dialog of ``confirm.py``, which reads ``/dev/tty``) is
    asked and answered by the human; nothing of the driver answers it."""
    rig, session = rig_for(rigs, tmp_path, "dialog")
    session.read_until(b"CHILD-QUESTION Proceed? [y/N]")
    session.send(b"y\n")
    session.read_until(b"CHILD-ANSWER-yes")
    session.read_until(PAUSE)
    session.send(b"\n")
    assert session.wait() == 0
    assert rig.child()["answer"] == "yes"
    assert rig.driver()["termios_equal"] is True


def test_the_child_may_leave_the_terminal_raw_and_it_comes_back_as_it_was(
    rigs: list[Rig], tmp_path: Path
) -> None:
    rig, session = rig_for(rigs, tmp_path, "scramble")
    session.read_until(b"CHILD-MARKER")
    rig.release_child()
    session.read_until(PAUSE)
    session.send(b"\n")
    assert session.wait() == 0
    assert rig.driver()["termios_equal"] is True
    session.drain()
    assert session.attributes_after() == session.before


def test_typeahead_typed_during_the_child_is_discarded(rigs: list[Rig], tmp_path: Path) -> None:
    rig, session = rig_for(rigs, tmp_path)
    session.read_until(b"CHILD-MARKER")
    mark = len(session.output)
    session.send(b"QQQ\nq")  # a whole line and a partial one, typed while the child runs
    session.read_until(b"QQQ", after=mark)  # the terminal has taken them (it echoes)
    rig.release_child()
    session.read_until(PAUSE)
    session.send(b"\n")
    assert session.wait() == 0
    assert rig.driver()["typeahead_left"] is False  # nothing of it is left for the app


def test_typeahead_typed_before_the_child_starts_never_reaches_it(
    rigs: list[Rig], tmp_path: Path
) -> None:
    rig = Rig(tmp_path, "stdin", hold=True)
    rigs.append(rig)
    session = rig.session
    session.read_until(b"DRIVER-HOLD")
    session.send(b"BEFORE\n")
    session.read_until(b"BEFORE", after=session.output.index(b"DRIVER-HOLD"))
    rig.release_hold()
    session.read_until(PAUSE)
    session.send(b"\n")
    assert session.wait() == 0
    assert rig.child()["stdin"] == ""


@pytest.mark.parametrize(("signum", "code"), [(signal.SIGTERM, 143), (signal.SIGHUP, 129)])
def test_a_signal_reaches_the_childs_group_and_ends_the_run_with_its_code(
    rigs: list[Rig], tmp_path: Path, signum: signal.Signals, code: int
) -> None:
    rig, session = rig_for(rigs, tmp_path, "straggler")
    session.read_until(b"CHILD-MARKER")
    rig.grandchild_alive()
    child_pid = rig.child()["pid"]
    session.signal(signum)  # to the driver only; it forwards to the child's group
    assert session.wait() == code
    session.drain()
    assert PAUSE not in session.output  # no pause line after a signal
    driver = rig.driver()
    assert driver["interrupted"] == signum and driver["foreground"] is True
    assert driver["termios_equal"] is True
    assert not alive(child_pid)
    assert rig.grandchild_gone()  # the grandchild ignored SIGTERM and was killed after the grace
    assert session.attributes_after() == session.before


def test_a_child_that_ignores_sigterm_is_killed_after_the_grace(
    rigs: list[Rig], tmp_path: Path
) -> None:
    rig, session = rig_for(rigs, tmp_path, "ignore-term")
    session.read_until(b"CHILD-MARKER")
    child = rig.child()
    assert child["sigterm"] == "SIG_IGN"  # it set that itself; the driver never inherited one
    session.signal(signal.SIGTERM)
    assert session.wait() == 143
    assert not alive(child["pid"])
    assert rig.driver()["interrupted"] == signal.SIGTERM


def test_a_sigint_to_the_browse_is_ignored_while_the_child_runs(
    rigs: list[Rig], tmp_path: Path
) -> None:
    """A real Ctrl-C reaches the child's foreground group; a SIGINT sent to the browse itself does
    nothing, and the handler that ends the screen is back after the child."""
    rig, session = rig_for(rigs, tmp_path)
    session.read_until(b"CHILD-MARKER")
    session.signal(signal.SIGINT)
    rig.release_child()  # the child is still running and finishes on its own
    session.read_until(PAUSE)
    session.send(b"\n")
    assert session.wait() == 0
    driver = rig.driver()
    assert driver["sigint_after"] == "None" and driver["interrupted"] is None


def test_a_child_that_stops_itself_is_continued_and_the_wait_is_for_the_child(
    rigs: list[Rig], tmp_path: Path
) -> None:
    rig, session = rig_for(rigs, tmp_path, "stop-self")
    session.read_until(b"CHILD-MARKER")  # only printed after it was continued
    assert rig.child()["foreground"] is True
    rig.release_child()
    session.read_until(PAUSE)
    session.send(b"\n")
    assert session.wait() == 0
    assert rig.driver()["exit_code"] == 0


def test_what_is_left_of_the_group_after_the_leader_exits_is_stopped(
    rigs: list[Rig], tmp_path: Path
) -> None:
    rig, session = rig_for(rigs, tmp_path, "straggler")
    session.read_until(b"CHILD-MARKER")
    rig.grandchild_alive()
    assert not rig.grandchild_gone()
    rig.release_child()  # the leader exits; the grandchild ignores SIGTERM
    session.read_until(PAUSE)
    assert rig.grandchild_gone()  # stopped before the pause line, SIGKILL after the grace
    session.send(b"\n")
    assert session.wait() == 0


def test_a_signal_before_the_start_starts_nothing(rigs: list[Rig], tmp_path: Path) -> None:
    rig, session = rig_for(rigs, tmp_path, PTY_DRIVER_PRESIGNAL=str(int(signal.SIGTERM)))
    assert session.wait() == 143
    assert not rig.child_report.exists()  # the child never ran
    assert rig.driver()["interrupted"] == signal.SIGTERM


def test_without_a_controlling_terminal_nothing_runs(tmp_path: Path) -> None:
    code = (
        "import sys\n"
        "from ticket_work.gateway import Gateway, GatewayError\n"
        "try:\n"
        "    Gateway().run_terminal([sys.executable, '-c', 'print(1)'], env={}, label='x',\n"
        "                           notice='n', pending_signal=lambda: None)\n"
        "except GatewayError as exc:\n"
        "    print('refused', exc)\n"
    )
    env = isolated_env(tmp_path)
    env["PYTHONPATH"] = str(ROOT / "src")
    done = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        start_new_session=True,  # no controlling terminal
        check=False,
    )
    assert done.stdout.startswith("refused no terminal"), done


def test_a_missing_program_is_file_not_found(tmp_path: Path) -> None:
    from ticket_work.gateway import Gateway

    with pytest.raises(FileNotFoundError):
        Gateway().run_terminal(
            [str(tmp_path / "absent")],
            env={},
            label="x",
            notice="n",
            pending_signal=lambda: None,
        )
