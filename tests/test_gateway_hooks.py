"""``Gateway.run_hook``: a hook runs in its own process group; the whole group is stopped.

The tests start real children. Every group id is recorded at launch (``on_group``) and a teardown
signals exactly those groups, so a failing test never leaves a child behind.
"""

from __future__ import annotations

import os
import signal
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from ticket_work import gateway as gateway_module
from ticket_work.gateway import Gateway, HookRun

# A grandchild that ignores SIGTERM, records its pid and sleeps; the leader does the same and then
# waits for it.
STUBBORN_TREE = """
import os, signal, subprocess, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
child = subprocess.Popen([sys.executable, "-c",
    "import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN);"
    "open(os.environ['PIDFILE'], 'w').write(str(os.getpid())); time.sleep(300)"])
open(os.environ['LEADERFILE'], 'w').write(str(os.getpid()))
time.sleep(300)
"""
# The leader exits at once and leaves a background grandchild in the group.
ORPHAN_MAKER = """
import os, subprocess, sys
subprocess.Popen([sys.executable, "-c",
    "import os, time; open(os.environ['PIDFILE'], 'w').write(str(os.getpid())); time.sleep(300)"])
import time
while not os.path.exists(os.environ['PIDFILE']) or not open(os.environ['PIDFILE']).read():
    time.sleep(0.01)
"""
# The code of a hook starts after the group is made; wait for the file with the pid.


def py(code: str) -> list[str]:
    return [sys.executable, "-c", code]


def alive(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (FileNotFoundError, ProcessLookupError):
        return False
    except OSError:
        return True
    return state != "Z"


def wait_for(path: Path, seconds: float = 10.0) -> int:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if path.exists() and path.read_text():
            return int(path.read_text())
        time.sleep(0.01)
    raise AssertionError(f"{path.name} was not written")


class Groups:
    """The process groups the test's hooks started, recorded at launch."""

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
            os.killpg(pgid, signal.SIGKILL)  # exactly the group recorded at launch
        except (ProcessLookupError, PermissionError):
            pass


def gateway() -> Gateway:
    return Gateway(stop_grace=0.3)


def run(
    groups: Groups, argv: list[str], *, stdin: str = "", timeout: float = 10.0, **extra: object
) -> HookRun:
    env = {"PATH": "/nonexistent-dir", **{k: str(v) for k, v in extra.items()}}
    return gateway().run_hook(argv, stdin=stdin, timeout=timeout, env=env, on_group=groups)


def test_a_hook_gets_the_payload_on_stdin_and_reports_its_streams(groups: Groups) -> None:
    result = run(
        groups,
        py("import sys; sys.stdout.write(sys.stdin.read()); sys.stderr.write('why'); sys.exit(7)"),
        stdin='{"k": "é中"}',
    )
    assert (result.exit_code, result.stdout, result.stderr) == (7, '{"k": "é中"}', "why")
    assert not result.timed_out
    assert not result.output_too_large


def test_the_environment_is_exactly_the_given_one(groups: Groups) -> None:
    result = run(groups, py("import os; print(*sorted(os.environ))"), ONLY_THIS="1")
    assert set(result.stdout.split()) <= {"PATH", "ONLY_THIS", "LC_CTYPE", "PWD"}
    assert {"PATH", "ONLY_THIS"} <= set(result.stdout.split())


def test_the_hook_leads_its_own_process_group(groups: Groups) -> None:
    result = run(groups, py("import os; print(os.getpgrp(), os.getpid())"))
    pgrp, pid = (int(v) for v in result.stdout.split())
    assert pgrp == pid == result.pgid != os.getpgrp()
    assert groups.ids == [result.pgid]


def test_a_timeout_kills_the_whole_group_even_when_sigterm_is_ignored(
    groups: Groups, tmp_path: Path
) -> None:
    started = time.monotonic()
    result = run(
        groups,
        py(STUBBORN_TREE),
        timeout=1.0,
        PIDFILE=tmp_path / "grandchild",
        LEADERFILE=tmp_path / "leader",
    )
    assert result.timed_out
    assert result.exit_code == -signal.SIGKILL
    assert time.monotonic() - started < 8
    grandchild = int((tmp_path / "grandchild").read_text())
    leader = int((tmp_path / "leader").read_text())
    time.sleep(0.2)
    assert not alive(grandchild)
    assert not alive(leader)


def test_a_grandchild_left_behind_by_an_exited_hook_is_killed(
    groups: Groups, tmp_path: Path
) -> None:
    result = run(groups, py(ORPHAN_MAKER), PIDFILE=tmp_path / "grandchild")
    assert result.exit_code == 0
    assert not result.timed_out
    pid = int((tmp_path / "grandchild").read_text())
    time.sleep(0.2)
    assert not alive(pid)


def test_a_hook_that_writes_without_bound_is_stopped_and_its_output_capped(
    groups: Groups,
) -> None:
    code = "import sys\nwhile True:\n    sys.stdout.write('x' * 65536)\n    sys.stdout.flush()\n"
    started = time.monotonic()
    result = gateway().run_hook(
        py(code),
        stdin="",
        timeout=30.0,
        env={"PATH": "/nonexistent-dir"},
        output_cap=100_000,
        on_group=groups,
    )
    assert result.output_too_large
    assert not result.timed_out
    assert len(result.stdout) == 100_000
    assert time.monotonic() - started < 10


def test_a_hook_that_writes_past_the_cap_and_exits_at_once_is_still_over_the_cap(
    groups: Groups, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Deterministic: a slow poll, so the leader is gone before any poll looks at the file size.
    monkeypatch.setattr(gateway_module, "_POLL_SECONDS", 1.0)
    code = "import sys; sys.stdout.write('x' * 300000)"
    result = gateway().run_hook(
        py(code),
        stdin="",
        timeout=10.0,
        env={"PATH": "/nonexistent-dir"},
        output_cap=100_000,
        on_group=groups,
    )
    assert result.exit_code == 0
    assert result.output_too_large
    assert len(result.stdout) == 100_000


def test_a_sigterm_ignoring_writer_is_killed_at_once_and_writes_little(
    groups: Groups, tmp_path: Path
) -> None:
    code = (
        "import signal, sys, os\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "progress = open(os.environ['PROGRESS'], 'w')\n"
        "total = 0\n"
        "while True:\n"
        "    sys.stdout.write('x' * 65536)\n"
        "    sys.stdout.flush()\n"
        "    total += 65536\n"
        "    progress.seek(0)\n"
        "    progress.write(str(total))\n"
        "    progress.flush()\n"
    )
    started = time.monotonic()
    # A long grace: a stop that waited for it would take far longer than the assertion below.
    result = Gateway(stop_grace=20.0).run_hook(
        py(code),
        stdin="",
        timeout=60.0,
        env={"PATH": "/nonexistent-dir", "PROGRESS": str(tmp_path / "progress")},
        output_cap=100_000,
        on_group=groups,
    )
    assert time.monotonic() - started < 5
    assert result.output_too_large
    assert result.exit_code == -signal.SIGKILL
    # Bounded by the poll interval, not by the grace period (which allowed hundreds of MiB).
    assert int((tmp_path / "progress").read_text()) < 256 * 1024 * 1024


def test_an_interrupt_after_the_launch_still_kills_the_group(
    groups: Groups, tmp_path: Path
) -> None:
    recorded: list[int] = []

    def interrupt(pgid: int) -> None:
        recorded.append(pgid)
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        gateway().run_hook(
            py(ORPHAN_MAKER),
            stdin="",
            timeout=10.0,
            env={"PATH": "/nonexistent-dir", "PIDFILE": str(tmp_path / "g")},
            on_group=interrupt,
        )
    groups(recorded[0])
    with pytest.raises(ProcessLookupError):
        os.killpg(recorded[0], 0)


@pytest.mark.parametrize("pgid", [0, 1, -1, "own"])
def test_a_group_id_that_was_not_recorded_is_never_signalled(
    pgid: int | str, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "killpg", lambda g, s: calls.append((g, s)))
    target = os.getpgrp() if pgid == "own" else pgid
    assert isinstance(target, int)
    gateway_module._signal_group(target, signal.SIGKILL)
    assert calls == []


def test_an_interrupt_before_the_group_id_is_recorded_kills_the_hook_group(
    groups: Groups, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_popen = gateway_module.subprocess.Popen
    started: list[int] = []

    class InterruptedPopen(real_popen):  # type: ignore[type-arg, misc]
        armed = False

        @property
        def pid(self) -> int:  # type: ignore[override]
            if self.armed:
                self.armed = False
                raise KeyboardInterrupt  # lands between Popen returning and the pgid assignment
            return self._pid

        @pid.setter
        def pid(self, value: int) -> None:  # pyright: ignore[reportIncompatibleVariableOverride]
            self._pid = value

        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)  # type: ignore[call-overload]
            started.append(self._pid)
            self.armed = True

    calls: list[int] = []
    real_killpg = os.killpg

    def record(pgid: int, sig: int) -> None:
        calls.append(pgid)
        real_killpg(pgid, sig)

    monkeypatch.setattr(gateway_module.subprocess, "Popen", InterruptedPopen)
    monkeypatch.setattr(os, "killpg", record)
    try:
        with pytest.raises(KeyboardInterrupt):
            gateway().run_hook(
                py(ORPHAN_MAKER),
                stdin="",
                timeout=10.0,
                env={"PATH": "/nonexistent-dir", "PIDFILE": str(tmp_path / "g")},
            )
    finally:
        groups(started[0])
    assert 0 not in calls
    assert started[0] in calls
    with pytest.raises(ProcessLookupError):
        real_killpg(started[0], 0)


def test_a_missing_program_is_reported_and_nothing_starts(groups: Groups) -> None:
    with pytest.raises(FileNotFoundError):
        run(groups, ["/nonexistent-dir/hook"])
    assert groups.ids == []


def test_a_bare_name_is_looked_up_only_on_the_given_path(groups: Groups, tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        run(groups, ["sh", "-c", "true"])
