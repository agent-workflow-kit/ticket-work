"""The terminal children of ``browse`` on a real pseudo-terminal (docs/design/browse-tui.md, A-4).

The real ``ticket-work browse`` runs through ``tests/pty_browse_driver.py``, which only changes the
command the gateway starts for this tool: ``tests/pty_child.py`` prints a marker, reports its
process group and whether it holds the terminal, and blocks on a FIFO the test releases. One test
runs the real ``ticket-work sync`` as the child, to check the vector against the real parser.

Every wait is on terminal output or on the exit of the one process the harness started, and is
bounded; nothing sleeps for timing. Only that process is signaled; a group a failed test left
behind is stopped by the pid the child reported. These need the Textual extra and skip without it.
"""

from __future__ import annotations

import json
import os
import re
import select
import signal
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.helpers import require_textual

require_textual()

from tests.ptyharness import PtySession  # noqa: E402
from tests.storefix import add_item, add_pending, open_store, setup_environment  # noqa: E402

DRIVER = str(Path(__file__).with_name("pty_browse_driver.py"))
ALT_ON = b"\x1b[?1049h"
LEAVE_ALT = b"\x1b[?1049l"
PAUSE = b"press enter to return"
ACTOR = "human:tester"


class Rig:
    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        mode: str = "plain",
        *args: str,
        real_child: bool = False,
    ) -> None:
        setup_environment(monkeypatch)
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
        with open_store() as store:
            add_item(store, "s:K-1", title="first title")
            add_item(store, "s:K-2", title="second title")
            add_pending(store, "s:K-1", "pd-aaaaaaaa")
        config = tmp_path / "xdg-config" / "ticket-work"
        config.mkdir(parents=True)
        (config / "config.yaml").write_text("browse: {refresh_interval: 0}\n", encoding="utf-8")
        self.root = tmp_path
        self.fifo = tmp_path / "release"
        self.alive = tmp_path / "alive"
        self.report = tmp_path / "child.json"
        self.term_file = tmp_path / "term"
        os.mkfifo(self.fifo)
        os.mkfifo(self.alive)
        self.release_end = os.open(self.fifo, os.O_RDWR | os.O_NONBLOCK)
        self.alive_end = os.open(self.alive, os.O_RDONLY | os.O_NONBLOCK)
        env = {
            "TICKET_WORK_INSTANCE": "t",
            "PTY_CHILD_MODE": mode,
            "PTY_CHILD_FIFO": str(self.fifo),
            "PTY_CHILD_ALIVE": str(self.alive),
            "PTY_CHILD_REPORT": str(self.report),
            "PTY_CHILD_TERMFILE": str(tmp_path / "term"),
        }
        python_args = ["-m", "ticket_work", "browse"] if real_child else [DRIVER]
        self.session = PtySession(
            [], tmp_path, python_args=[*python_args, "--actor", ACTOR, *args], extra_env=env
        )
        self.session.read_until(b"first title")

    def release(self) -> None:
        os.write(self.release_end, b"x")

    def child(self) -> dict[str, Any]:
        return json.loads(self.report.read_text(encoding="utf-8"))

    def grandchild_gone(self) -> bool:
        try:
            return os.read(self.alive_end, 1) == b""
        except BlockingIOError:
            return False

    def cleanup(self) -> None:
        if self.report.exists():
            try:
                os.killpg(self.child()["pgid"], signal.SIGKILL)
            except (ProcessLookupError, PermissionError, KeyError, ValueError):
                pass
        self.session.cleanup()
        for fd in (self.release_end, self.alive_end):
            try:
                os.close(fd)
            except OSError:
                pass


@pytest.fixture
def make(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    rigs: list[Rig] = []

    def build(mode: str = "plain", *args: str, real_child: bool = False) -> Rig:
        rig = Rig(tmp_path, monkeypatch, mode, *args, real_child=real_child)
        rigs.append(rig)
        return rig

    yield build
    for rig in rigs:
        rig.cleanup()


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def back_in_the_list(rig: Rig, mark: int) -> None:
    """After a child the screen is drawn again, whole: the alternate screen is entered again and
    the header and the rows come again."""
    rig.session.read_until(ALT_ON, after=mark)
    rig.session.read_until(b"ticket-work browse", after=mark)
    rig.session.read_until(b"first title", after=mark)


def enter_and_return(rig: Rig) -> None:
    """Enter at the pause line, then wait until the list is painted again: a key sent sooner could
    be read with the Enter (the pause reads whatever is there) and is discarded by design."""
    after = len(rig.session.output)
    rig.session.send(b"\n")
    rig.session.read_until(ALT_ON, after=after)
    rig.session.read_until(b"first title", after=after)


def test_s_runs_the_child_on_the_terminal_in_its_own_group_and_the_list_is_read_again(
    make: Any,
) -> None:
    rig: Rig = make()
    session = rig.session
    mark = len(session.output)
    session.send(b"s")
    session.read_until(b"CHILD-MARKER", after=mark)
    assert b"running `ticket-work" in session.output[mark:]  # the one-line notice
    child = rig.child()
    assert child["argv"] == [f"--actor={ACTOR}", "sync", "--", "s:K-1"]
    assert child["foreground"] is True  # it holds the terminal
    assert child["pgid"] == child["pid"] != session.pid  # a group of its own...
    assert child["sid"] == session.pid  # ...in the browse's session (its leader is the browse)
    assert child["sigint"] != "SIG_IGN"  # a SIGINT leaves no ignored handler in the child
    assert LEAVE_ALT in session.output[mark:]  # the screen was left for the child
    with open_store() as store:  # the store changes while the child runs; no key, no refresh
        add_item(store, "s:K-3", title="late arrival")
    rig.release()
    session.read_until(b"[sync exited 0] press enter to return", after=mark)
    session.send(b"\n")
    after = len(session.output)
    back_in_the_list(rig, mark)
    session.read_until(b"late arrival", after=after)  # re-read after the child
    session.read_until(b"sync s:K-1 exited 0", after=after)  # the status line says so
    session.send(b"q")
    assert session.wait() == 0
    session.drain()
    assert session.attributes_after() == session.before  # termios equal to the start


@pytest.mark.parametrize(
    ("key", "argv"),
    [
        (b"S", ["start", "--", "s:K-1"]),
        (b"u", ["resume", "--", "s:K-1"]),
        (b"x", ["stop", "--", "s:K-1"]),
        (b"c", ["confirm", "--", "pd-aaaaaaaa"]),
        (b"X", ["reject", "--", "pd-aaaaaaaa"]),
    ],
)
def test_each_key_runs_its_command_with_the_resolved_actor_and_no_yes(
    make: Any, key: bytes, argv: list[str]
) -> None:
    rig: Rig = make()
    session = rig.session
    session.send(key)
    session.read_until(b"CHILD-MARKER")
    assert rig.child()["argv"] == [f"--actor={ACTOR}", *argv]
    rig.release()
    session.read_until(PAUSE)
    enter_and_return(rig)
    session.send(b"q")
    assert session.wait() == 0


def test_the_tui_never_answers_a_dialog_of_the_command(make: Any) -> None:
    """The command's own question is asked on the terminal and only the human's key answers it:
    the human says no, and the child's answer is no (a TUI that answered would say yes)."""
    rig: Rig = make("dialog")
    session = rig.session
    session.send(b"s")
    session.read_until(b"CHILD-QUESTION Proceed? [y/N]")
    session.send(b"n\n")
    session.read_until(b"CHILD-ANSWER-no")
    session.read_until(PAUSE)
    enter_and_return(rig)
    session.send(b"q")
    assert session.wait() == 0
    assert rig.child()["answer"] == "no"


def test_typeahead_during_the_child_never_reaches_the_app(make: Any) -> None:
    rig: Rig = make()
    session = rig.session
    session.send(b"s")
    session.read_until(b"CHILD-MARKER")
    mark = len(session.output)
    session.send(b"qqq\nq")  # would quit the app if it reached it
    session.read_until(b"qqq", after=mark)  # the terminal has taken it (it echoes)
    rig.release()
    session.read_until(PAUSE)
    enter_and_return(rig)
    back_in_the_list(rig, mark)
    session.send(b"?")  # processed after any typeahead that survived: a quit would come first
    session.read_until(b"sync the item")
    assert session.process.poll() is None
    session.send(b"\x1b")
    session.send(b"q")
    assert session.wait() == 0


def test_a_child_with_hostile_output_owns_the_terminal_and_the_redraw_is_whole(
    make: Any,
) -> None:
    rig: Rig = make("hostile")
    session = rig.session
    mark = len(session.output)
    session.send(b"s")
    session.read_until(b"CHILD-MARKER", after=mark)
    session.read_until(b"\x1b[?1000h", after=mark)  # its bytes reach the terminal as they are
    assert b"\x1b]0;evil title\x07" in session.output
    rig.release()
    session.read_until(PAUSE, after=mark)
    after = len(session.output)
    session.send(b"\n")
    session.read_until(ALT_ON, after=after)
    session.read_until(b"ticket-work browse", after=after)  # the header and every row again
    session.read_until(b"second title", after=after)
    session.send(b"q")
    assert session.wait() == 0
    session.drain()
    assert session.attributes_after() == session.before


def test_a_child_killed_by_a_signal_is_named_and_the_screen_goes_on(make: Any) -> None:
    rig: Rig = make("killed")
    session = rig.session
    session.send(b"s")
    session.read_until(b"CHILD-MARKER")
    rig.release()
    session.read_until(b"[sync killed by signal 9] press enter to return")
    mark = len(session.output)
    session.send(b"\n")
    session.read_until(b"sync s:K-1 killed by signal 9", after=mark)
    session.send(b"q")
    assert session.wait() == 0


def test_a_child_that_leaves_the_terminal_raw_does_not_break_the_screen(make: Any) -> None:
    rig: Rig = make("scramble")
    session = rig.session
    session.send(b"s")
    session.read_until(b"CHILD-MARKER")
    rig.release()
    session.read_until(PAUSE)
    enter_and_return(rig)
    session.send(b"q")
    assert session.wait() == 0
    session.drain()
    assert session.attributes_after() == session.before


def test_ctrl_z_in_the_child_does_not_leave_the_screen_waiting(make: Any) -> None:
    rig: Rig = make("stop-self")
    session = rig.session
    session.send(b"s")
    session.read_until(b"CHILD-MARKER")  # continued by the browse, not by a key
    rig.release()
    session.read_until(PAUSE)
    enter_and_return(rig)
    session.send(b"q")
    assert session.wait() == 0


@pytest.mark.parametrize(("signum", "code"), [(signal.SIGTERM, 143), (signal.SIGHUP, 129)])
def test_a_signal_to_the_browse_reaches_the_childs_group_and_ends_it_with_its_code(
    make: Any, signum: signal.Signals, code: int, tmp_path: Path
) -> None:
    target = tmp_path / "out.json"
    rig: Rig = make("straggler", "--result-file", str(target))
    session = rig.session
    session.send(b"s")
    session.read_until(b"CHILD-MARKER")
    deadline = time.monotonic() + 30  # the grandchild reports on the FIFO (bounded)
    reported = False
    while not reported and time.monotonic() < deadline:
        ready, _, _ = select.select([rig.alive_end], [], [], 0.2)
        reported = bool(ready) and os.read(rig.alive_end, 1) == b"x"
    assert reported
    child_pid = rig.child()["pid"]
    session.signal(signum)
    assert session.wait() == code
    session.drain()
    assert not alive(child_pid)
    assert rig.grandchild_gone()  # it ignored SIGTERM and was killed after the grace
    assert PAUSE not in session.output
    assert session.attributes_after() == session.before
    tail = session.output.rsplit(LEAVE_ALT, 1)[1]
    assert re.sub(rb"\x1b\[[0-9;?]*[ -/]*[@-~]", b"", tail).strip() == b""  # nothing printed after
    assert not target.exists()  # nothing written, the result file included


def test_keys_already_read_before_the_child_started_never_act_after_it(make: Any) -> None:
    """``sq`` arrives in one read: Textual's input thread has both keys when the ``s`` starts the
    child, and the ``q`` behind it must not quit the screen once the child is done (50)."""
    rig: Rig = make()
    session = rig.session
    session.send(b"sq")
    session.read_until(b"CHILD-MARKER")
    rig.release()
    session.read_until(PAUSE)
    enter_and_return(rig)
    session.send(b"?")  # processed after the queued ``q``: a quit would come first
    session.read_until(b"sync the item")
    assert session.process.poll() is None
    session.send(b"\x1b")
    session.send(b"q")
    assert session.wait() == 0


def test_sigterm_reaches_the_child_first_and_a_child_that_handles_it_is_not_killed(
    make: Any,
) -> None:
    rig: Rig = make("trap-term")
    session = rig.session
    session.send(b"s")
    session.read_until(b"CHILD-MARKER")
    session.signal(signal.SIGTERM)
    assert session.wait() == 143
    assert rig.term_file.read_text(encoding="utf-8") == "got SIGTERM"
    session.drain()
    assert session.attributes_after() == session.before


def test_a_child_that_ignores_sigterm_is_killed_and_the_browse_ends_with_143(make: Any) -> None:
    rig: Rig = make("ignore-term")
    session = rig.session
    session.send(b"s")
    session.read_until(b"CHILD-MARKER")
    child = rig.child()
    session.signal(signal.SIGTERM)
    assert session.wait() == 143
    assert not alive(child["pid"])
    session.drain()
    assert session.attributes_after() == session.before


def test_a_sigint_sent_to_the_browse_does_not_end_it_while_a_child_runs(make: Any) -> None:
    rig: Rig = make()
    session = rig.session
    session.send(b"s")
    session.read_until(b"CHILD-MARKER")
    session.signal(signal.SIGINT)
    rig.release()  # the child was not touched and finishes on its own
    session.read_until(PAUSE)
    enter_and_return(rig)
    session.send(b"?")
    session.read_until(b"sync the item")
    assert session.process.poll() is None
    session.send(b"\x1b")
    session.signal(signal.SIGINT)  # after the child the handler that ends the screen is back
    assert session.wait() == 130
    session.drain()
    assert session.attributes_after() == session.before


def test_the_real_command_is_started_with_a_vector_its_parser_accepts(make: Any) -> None:
    """No fake child: ``ticket-work sync -- s:K-1`` with the resolved actor runs for real (the
    siblings are not installed in the test environment, so it fails with a lower-tool exit, never
    with a usage error), and the screen comes back with its result."""
    rig: Rig = make(real_child=True)
    session = rig.session
    session.send(b"s")
    session.read_until(b"press enter to return")
    found = re.search(rb"\[sync exited (\d+)\] press enter to return", session.output)
    assert found is not None
    assert int(found.group(1)) not in (2,)  # exit 2 is a usage error: the vector was refused
    mark = len(session.output)
    session.send(b"\n")
    session.read_until(b"sync s:K-1 exited " + found.group(1), after=mark)
    session.send(b"q")
    assert session.wait() == 0
