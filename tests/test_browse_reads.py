"""The read worker of ``browse``: reads run off the UI thread, a read that answers after a newer
one is dropped, a failure is a code and never an exception, and ``stop`` joins every thread. No
Textual; every wait is on an event or a bounded poll."""

from __future__ import annotations

import os
import signal
import sys
import threading
import time
from typing import Any

import pytest

from ticket_work import query
from ticket_work.browse import reads
from ticket_work.gateway import STOP_GRACE_SECONDS, Gateway
from ticket_work.statedir import StateError


def wait_for(reader: reads.Reads, count: int = 1) -> list[reads.Result]:
    """Collect results until ``count`` arrived, bounded."""
    out: list[reads.Result] = []
    deadline = time.monotonic() + 30
    while len(out) < count and time.monotonic() < deadline:
        out += reader.poll()
        time.sleep(0.001)
    assert len(out) >= count
    return out


def test_a_read_runs_off_the_calling_thread_and_is_delivered_once() -> None:
    reader = reads.Reads()
    seen: list[int] = []
    seq = reader.submit("rows", lambda: seen.append(threading.get_ident()) or ["a"])
    (result,) = wait_for(reader)
    assert result.kind == "rows" and result.seq == seq and result.value == ["a"]
    assert result.error is None
    assert seen[0] != threading.get_ident()
    assert reader.poll() == []
    assert reader.stop() is True


def test_a_failure_is_a_code_never_an_exception() -> None:
    reader = reads.Reads()

    def fail() -> Any:
        raise StateError("state_io", "disk \x1b[31m gone")

    # Each answer is collected before the next read is submitted: two reads of one kind that are
    # in flight together may legitimately answer newest first, and the older answer is then dropped
    # (test_an_answer_after_a_newer_one_is_dropped), so submitting them together would be a race.
    reader.submit("rows", fail)
    (first,) = wait_for(reader)
    reader.submit("detail", lambda: 1 / 0, key="s:K-1")
    (second,) = wait_for(reader)
    reader.submit("rows", lambda: (_ for _ in ()).throw(query.QueryError("too_expensive", "x")))
    (third,) = wait_for(reader)
    assert (first.kind, first.error) == ("rows", "state_io")
    assert (second.kind, second.error) == ("detail", "internal")
    assert (third.kind, third.error) == ("rows", "too_expensive")
    reader.stop()


def test_the_newest_read_of_a_kind_is_delivered_whatever_order_they_finish_in() -> None:
    reader = reads.Reads()
    release_new = threading.Event()
    old = reader.submit("rows", lambda: "old")
    (first,) = wait_for(reader)
    new = reader.submit("rows", lambda: release_new.wait(30) and "new")
    release_new.set()
    (second,) = wait_for(reader)
    assert (first.seq, first.value) == (old, "old")
    assert (second.seq, second.value) == (new, "new")
    reader.stop()


def test_an_answer_after_a_newer_one_is_dropped() -> None:
    reader = reads.Reads()
    release_old = threading.Event()
    reader.submit("rows", lambda: release_old.wait(30) and "old")
    new = reader.submit("rows", lambda: "new")
    (first,) = wait_for(reader)
    assert first.seq == new and first.value == "new"
    release_old.set()
    deadline = time.monotonic() + 30
    while reader.alive and time.monotonic() < deadline:  # the old read ends on its own, no stop
        time.sleep(0.001)
    assert reader.alive == 0
    assert reader.busy("rows") is True  # its answer waits in the queue ...
    assert reader.poll() == []  # ... and poll itself drops it
    assert reader.busy("rows") is False
    reader.stop()


def test_a_thread_that_cannot_start_answers_with_a_code_and_stop_still_works(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = reads.Reads()

    def refuse(self: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", refuse)
    seq = reader.submit("detail", lambda: "never", key="s:K-1")
    monkeypatch.undo()
    assert seq == 1
    (result,) = reader.poll()
    assert (result.kind, result.seq, result.key) == ("detail", 1, "s:K-1")
    assert result.error == "internal" and result.value is None
    assert reader.alive == 0
    assert reader.stop() is True  # no unstarted thread is left to join
    later = reads.Reads()
    assert later.submit("rows", lambda: "ok") == 1
    assert [r.value for r in wait_for(later)] == ["ok"]
    later.stop()


def test_busy_can_name_the_key() -> None:
    reader = reads.Reads()
    release = threading.Event()
    reader.submit("detail", lambda: release.wait(30), key="s:K-1")
    assert reader.busy("detail", "s:K-1", any_key=False) is True
    assert reader.busy("detail", "s:K-2", any_key=False) is False
    assert reader.busy("detail") is True
    release.set()
    wait_for(reader)
    assert reader.busy("detail", "s:K-1", any_key=False) is False
    reader.stop()


def test_kinds_are_independent() -> None:
    reader = reads.Reads()
    release = threading.Event()
    reader.submit("rows", lambda: release.wait(30) and "rows")
    reader.submit("detail", lambda: "detail", key="s:K-1")
    (first,) = wait_for(reader)
    assert first.kind == "detail" and first.key == "s:K-1"
    release.set()
    (second,) = wait_for(reader)
    assert second.kind == "rows"
    reader.stop()


def test_busy_tracks_unanswered_reads_of_a_kind() -> None:
    reader = reads.Reads()
    release = threading.Event()
    assert reader.busy("rows") is False
    reader.submit("rows", lambda: release.wait(30))
    assert reader.busy("rows") is True and reader.busy("detail") is False
    release.set()
    wait_for(reader)
    assert reader.busy("rows") is False
    reader.stop()


def test_stop_joins_every_thread_and_drops_late_results() -> None:
    reader = reads.Reads()
    release = threading.Event()
    reader.submit("rows", lambda: release.wait(30))
    assert reader.alive == 1
    timer = threading.Timer(0.05, release.set)
    timer.start()
    assert reader.stop(timeout=30) is True
    timer.join()
    assert reader.alive == 0
    assert reader.poll() == []


def test_stop_reports_a_thread_that_does_not_end() -> None:
    reader = reads.Reads()
    release = threading.Event()
    reader.submit("rows", lambda: release.wait(30))
    assert reader.stop(timeout=0.05) is False  # reported, not killed
    assert reader.alive == 1
    release.set()
    assert reader.stop(timeout=30) is True


def test_nothing_starts_after_stop() -> None:
    reader = reads.Reads()
    reader.stop()
    ran: list[int] = []
    assert reader.submit("rows", lambda: ran.append(1)) == 0
    assert reader.alive == 0 and ran == []


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (StateError("schema_newer", "x"), "schema_newer"),
        (StateError("unsafe_state_dir", "x"), "unsafe_state_dir"),
        (query.QueryError("too_expensive", "x"), "too_expensive"),
        (OSError("x"), "internal"),
        (StateError("Bad Reason \x1b[2J", "x"), "internal"),
        (KeyError("k"), "internal"),
    ],
)
def test_error_codes(exc: Exception, code: str) -> None:
    assert reads.error_code(exc) == code


def test_the_shutdown_join_outlasts_the_childs_sigterm_grace() -> None:
    assert reads.JOIN_SECONDS > STOP_GRACE_SECONDS


def test_a_sigterm_ignoring_child_is_killed_before_the_shutdown_join_ends(tmp_path: Any) -> None:
    """The cancel at shutdown sends SIGTERM, the child ignores it, the gateway's grace ends in
    SIGKILL, and the join (longer than the grace) sees the thread end: no child outlives it."""
    code = (
        "import os, signal, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "open(os.environ['PIDFILE'], 'w').write(str(os.getpid()))\n"
        "time.sleep(300)\n"
    )
    pgids: list[int] = []
    cancel = threading.Event()
    reader = reads.Reads()
    pidfile = str(tmp_path / "pid")
    env = {"PATH": "/nonexistent-dir", "PIDFILE": pidfile}

    def run() -> Any:
        return Gateway().run_hook(
            [sys.executable, "-c", code],
            stdin="",
            timeout=120.0,
            env=env,
            on_group=pgids.append,
            cancel=cancel.is_set,
        )

    reader.submit("action", run)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and not (os.path.exists(pidfile) and open(pidfile).read()):
        time.sleep(0.01)
    pid = int(open(pidfile).read())
    try:
        cancel.set()
        assert reader.stop() is True
        for _ in range(200):  # the killed child is reaped by the group's leader's parent
            try:
                os.killpg(pgids[0], 0)
            except ProcessLookupError:
                break
            time.sleep(0.01)
        else:
            raise AssertionError("the child group is still alive")
    finally:
        try:
            os.killpg(pgids[0], 0)
            os.killpg(pgids[0], signal.SIGKILL)
        except (ProcessLookupError, PermissionError, IndexError):
            pass
    assert pid > 0
