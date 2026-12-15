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
import threading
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
    """One run of the driver on a pty with its FIFOs and report files. It registers itself in
    ``made`` before anything is created, so a failure while it is built still closes what exists."""

    session: PtySession

    def __init__(
        self,
        made: list[Rig],
        root: Path,
        mode: str,
        *,
        extra: dict[str, str] | None = None,
        hold: bool = False,
    ) -> None:
        made.append(self)
        self.release_end = self.hold_end = self.alive_end = -1
        self.root = root
        self.fifo = root / "release"
        self.alive = root / "alive"
        self.hold = root / "hold"
        self.child_report = root / "child.json"
        self.driver_report = root / "driver.json"
        self.group_file = root / "group"  # the driver writes the child's pid here at the start
        self.term_file = root / "term"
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
            "PTY_CHILD_TERMFILE": str(self.term_file),
            "PTY_DRIVER_REPORT": str(self.driver_report),
            "PTY_DRIVER_GROUP": str(self.group_file),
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

    def stays_absent(self, path: Path, seconds: float = 1.5) -> bool:
        """Whether ``path`` does not appear within ``seconds``. A negative look, so it can only
        miss a fault on a slow host, never fail a good run."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if path.exists():
                return False
            time.sleep(0.05)
        return not path.exists()

    def group_ids(self) -> list[int]:
        """The group of the child, from its own report and from the pid the driver wrote right after
        the start (a child that never reported is found by the second)."""
        found: list[int] = []
        for read in (lambda: self.child()["pgid"], lambda: int(self.group_file.read_text())):
            try:
                found.append(read())
            except (OSError, KeyError, ValueError):
                pass
        return found

    def cleanup(self) -> None:
        for pgid in self.group_ids():
            try:  # a failed test: the group of the child is left only when the driver was killed
                os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        session = getattr(self, "session", None)
        if session is not None:
            session.cleanup()
        for fd in (self.release_end, self.hold_end, self.alive_end):
            if fd < 0:
                continue
            try:
                os.close(fd)
            except OSError:
                pass


@pytest.fixture
def rigs() -> Iterator[list[Rig]]:
    made: list[Rig] = []
    yield made
    for rig in made:
        rig.cleanup()


def rig_for(
    rigs: list[Rig], tmp_path: Path, mode: str = "plain", **extra: str
) -> tuple[Rig, PtySession]:
    folder = tmp_path / f"rig{len(rigs)}"
    folder.mkdir()
    rig = Rig(rigs, folder, mode, extra=extra)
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
    assert child["sigttou"] == "SIG_DFL" and child["sigttin"] == "SIG_DFL"  # never inherited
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
    assert driver["ttou_before"] == driver["ttou_after"] == "SIG_DFL"  # restored after the run
    assert driver["ttin_before"] == driver["ttin_after"] == "SIG_DFL"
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
    rig = Rig(rigs, tmp_path, "stdin", hold=True)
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
    driver = rig.driver()
    assert driver["interrupted"] == signal.SIGTERM
    assert driver["popen_calls"] == 0 and driver["pgid"] == 0  # nothing was even started


def test_sigterm_is_forwarded_and_a_child_that_handles_it_ends_on_its_own(
    rigs: list[Rig], tmp_path: Path
) -> None:
    """The group gets SIGTERM first: a child that traps it and exits 0 within the grace is not
    killed (no SIGKILL), and the run still ends as interrupted."""
    rig, session = rig_for(rigs, tmp_path, "trap-term", PTY_DRIVER_GRACE="10")
    session.read_until(b"CHILD-MARKER")
    session.signal(signal.SIGTERM)
    assert session.wait() == 143
    assert rig.term_file.read_text(encoding="utf-8") == "got SIGTERM"  # the child saw the signal
    driver = rig.driver()
    assert driver["interrupted"] == signal.SIGTERM
    assert driver["term_signal"] != signal.SIGKILL and driver["exit_code"] == 0  # not killed
    assert driver["foreground"] is True and driver["termios_equal"] is True


def test_output_stopped_by_ctrl_s_does_not_block_the_return(
    rigs: list[Rig], tmp_path: Path
) -> None:
    """Ctrl-S typed during the child stops the terminal's output (it is cooked while the child
    runs); the pause line must still be written and the run must end."""
    rig, session = rig_for(rigs, tmp_path, "xoff")
    session.read_until(b"CHILD-MARKER")
    session.send(b"\x13Z\n")  # XOFF, then a line (the line arrives after the stop was taken)
    session.read_until(PAUSE)
    session.send(b"\n")
    assert session.wait() == 0
    assert rig.driver()["exit_code"] == 0


def test_a_line_typed_during_the_child_does_not_answer_the_pause(
    rigs: list[Rig], tmp_path: Path
) -> None:
    """Typeahead is discarded before the pause line is printed: a whole line typed while the child
    ran is never taken for the Enter that ends the pause."""
    rig, session = rig_for(rigs, tmp_path)
    session.read_until(b"CHILD-MARKER")
    mark = len(session.output)
    session.send(b"x\n")
    session.read_until(b"x", after=mark)  # the terminal has taken it (it echoes)
    rig.release_child()
    session.read_until(PAUSE)
    assert rig.stays_absent(rig.driver_report)  # still waiting for a real Enter
    session.send(b"\n")
    assert session.wait() == 0


def test_the_hangup_of_a_terminal_while_the_child_runs_ends_it_without_a_signal_to_the_driver(
    rigs: list[Rig], tmp_path: Path
) -> None:
    """The driver ignores SIGHUP here (as a process that is not the session leader may never get
    it) and the child ignores it too: only the gateway looking at the terminal can notice."""
    rig, session = rig_for(rigs, tmp_path, "ignore-hup", PTY_DRIVER_IGNORE_HUP="1")
    session.read_until(b"CHILD-MARKER")
    child_pid = rig.child()["pid"]
    assert rig.child()["sighup"] == "SIG_IGN"
    session.close_slave()
    session.close_master()
    assert session.wait() == 0
    driver = rig.driver()
    assert driver["interrupted"] == signal.SIGHUP and driver["raised"] is None
    assert not alive(child_pid)  # SIGHUP was ignored: it was killed after the grace


def test_the_hangup_of_a_terminal_at_the_pause_line_ends_the_wait(
    rigs: list[Rig], tmp_path: Path
) -> None:
    rig, session = rig_for(rigs, tmp_path, PTY_DRIVER_IGNORE_HUP="1")
    session.read_until(b"CHILD-MARKER")
    rig.release_child()
    session.read_until(PAUSE)
    session.close_slave()
    session.close_master()
    assert session.wait() == 0
    driver = rig.driver()
    assert driver["interrupted"] == signal.SIGHUP and driver["raised"] is None


def test_a_failing_pending_signal_still_stops_the_group_and_restores_the_terminal(
    rigs: list[Rig], tmp_path: Path
) -> None:
    rig, session = rig_for(rigs, tmp_path, "scramble", PTY_DRIVER_RAISE="1")
    session.read_until(b"CHILD-MARKER")
    child_pid = rig.child()["pid"]
    assert session.wait() == 0
    driver = rig.driver()
    assert driver["raised"] == "RuntimeError: pending_signal failed"
    assert not alive(child_pid)
    assert driver["foreground"] is True and driver["termios_equal"] is True
    assert driver["ttou_after"] == "SIG_DFL" and driver["ttin_after"] == "SIG_DFL"


def test_a_failure_after_the_child_started_restores_the_terminal(
    rigs: list[Rig], tmp_path: Path
) -> None:
    """Off the main thread the start fails after the child is already running and the terminal is no
    longer as it was (the driver leaves it raw at that point): the group is stopped and the snapshot
    is applied."""
    rig, session = rig_for(rigs, tmp_path, PTY_DRIVER_THREAD="1")
    session.read_until(b"CHILD-MARKER")
    child_pid = rig.child()["pid"]
    assert session.wait() == 0
    driver = rig.driver()
    assert driver["raised"] == "GatewayError: a terminal child needs the main thread"
    assert not alive(child_pid)
    assert driver["foreground"] is True and driver["termios_equal"] is True
    assert driver["ttou_after"] == "SIG_DFL"


# --- the waits on a group, with a fake ``killpg`` (no process, deterministic) ----------------


class FakeGroup:
    """``os.killpg`` of a group that dies ``lifetime`` seconds after the first signal (never, when
    None); the signals it received are recorded."""

    def __init__(self, lifetime: float | None) -> None:
        self.lifetime = lifetime
        self.signals: list[int] = []
        self.first: float | None = None

    def __call__(self, pgid: int, sig: int) -> None:
        if self.first is None:
            self.first = time.monotonic()
        if sig == 0:
            if self.lifetime is not None and time.monotonic() - self.first >= self.lifetime:
                raise ProcessLookupError
            return
        self.signals.append(sig)


def test_a_group_that_dies_slowly_is_waited_for_until_it_is_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ticket_work import gateway

    group = FakeGroup(0.4)
    monkeypatch.setattr(os, "killpg", group)
    started = time.monotonic()
    gateway._wait_group_gone(424242)
    assert 0.4 <= time.monotonic() - started < 2.0  # waited for it, and not for the whole window


def test_a_group_that_never_dies_is_waited_for_a_bounded_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ticket_work import gateway

    monkeypatch.setattr(os, "killpg", FakeGroup(None))
    monkeypatch.setattr(gateway, "_KILL_WAIT_SECONDS", 0.3)
    started = time.monotonic()
    gateway._wait_group_gone(424242)
    assert 0.3 <= time.monotonic() - started < 5.0


def test_stragglers_that_end_within_the_grace_are_not_killed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ticket_work import gateway

    group = FakeGroup(0.3)
    monkeypatch.setattr(os, "killpg", group)
    gateway._stop_stragglers(424242, grace=10.0)
    assert group.signals == [signal.SIGTERM]  # no SIGKILL: it ended by itself


def test_stragglers_that_outlive_the_grace_are_killed_after_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ticket_work import gateway

    group = FakeGroup(None)
    monkeypatch.setattr(os, "killpg", group)
    monkeypatch.setattr(gateway, "_KILL_WAIT_SECONDS", 0.2)
    started = time.monotonic()
    gateway._stop_stragglers(424242, grace=0.3)
    assert group.signals == [signal.SIGTERM, signal.SIGKILL]
    assert time.monotonic() - started >= 0.3


def test_the_pause_wait_keeps_polling_signals_when_select_reports_ready_but_nothing_is_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Some systems report ``/dev/tty`` readable without data; a blocking read would then never
    see the signal that comes. The descriptor is read without blocking."""
    import types

    from ticket_work import gateway

    reader, writer = os.pipe()
    watchdog = threading.Timer(10.0, lambda: os.write(writer, b"x"))  # frees a blocked read
    watchdog.start()
    monkeypatch.setattr(
        gateway, "select", types.SimpleNamespace(select=lambda r, w, x, t: (list(r), [], []))
    )
    polls: list[int] = []

    def pending() -> int | None:
        polls.append(1)
        return int(signal.SIGTERM) if len(polls) > 3 else None

    started = time.monotonic()
    try:
        gateway._await_enter(reader, pending)
        assert time.monotonic() - started < 5.0 and len(polls) == 4
        assert os.get_blocking(reader) is True  # the descriptor is left as it was
    finally:
        watchdog.cancel()
        os.close(reader)
        os.close(writer)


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
