"""Leases: taken over only when the holder is dead, never on age; the sync rerun flag."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.helpers import isolated_env
from ticket_work.leases import Lease, Leases, ProcessProbe, read_proc_start
from ticket_work.statedir import StateError
from ticket_work.store import Store

ORPHAN = 15 * 60.0


class FakeProbe(ProcessProbe):
    """A probe whose process table and boot id the test controls."""

    def __init__(self) -> None:
        super().__init__()
        self.alive: dict[int, str] = {}
        self.boot = "boot-1"

    def start_of(self, pid: int) -> str | None:
        return self.alive.get(pid)

    def boot_id(self) -> str:
        return self.boot


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    with Store.open("h", state_dir=tmp_path / "s") as opened:
        yield opened


@pytest.fixture
def probe() -> FakeProbe:
    fake = FakeProbe()
    fake.alive[os.getpid()] = "100"
    return fake


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def leases(store: Store, probe: FakeProbe, clock: Clock) -> Leases:
    return Leases(store, probe, clock=clock, sleep=clock.sleep)


def put_row(
    store: Store,
    *,
    kind: str = "ticket",
    key: str = "s:K-1",
    pid: int,
    start: str,
    boot: str = "boot-1",
    taken_at: float = 1_000_000.0,
    generation: int = 1,
) -> None:
    with store.transaction() as conn:
        conn.execute(
            "INSERT INTO leases(kind, key, pid, pid_start, boot_id, taken_at, generation) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (kind, key, pid, start, boot, taken_at, generation),
        )


# --- taking and releasing --------------------------------------------------------------------


def test_take_records_pid_start_boot_and_time(leases: Leases, clock: Clock) -> None:
    lease = leases.acquire("ticket", "s:K-1", timeout=0)
    info = leases.info("ticket", "s:K-1")
    assert info is not None
    assert (info.pid, info.pid_start, info.boot_id) == (os.getpid(), "100", "boot-1")
    assert info.taken_at == clock.now and info.generation == 1 and info.alive
    lease.release()
    assert leases.info("ticket", "s:K-1") is None


def test_context_manager_releases_even_on_error(leases: Leases) -> None:
    with pytest.raises(RuntimeError), leases.acquire("ticket", "s:K-1", timeout=0):
        raise RuntimeError("boom")
    assert leases.info("ticket", "s:K-1") is None


def test_release_twice_is_harmless(leases: Leases) -> None:
    lease = leases.acquire("ticket", "s:K-1", timeout=0)
    lease.release()
    lease.release()


def test_different_keys_and_kinds_do_not_collide(leases: Leases) -> None:
    a = leases.acquire("ticket", "s:K-1", timeout=0)
    b = leases.acquire("ticket", "s:K-2", timeout=0)
    c = leases.acquire("sync", "", timeout=0)
    assert {a.key, b.key, c.kind} == {"s:K-1", "s:K-2", "sync"}


@pytest.mark.parametrize("kind", ["", "other", "TICKET"])
def test_unknown_kind_is_refused(leases: Leases, kind: str) -> None:
    with pytest.raises(StateError) as err:
        leases.acquire(kind, "x", timeout=0)
    assert err.value.reason == "state_invalid"


# --- a live holder is never displaced ---------------------------------------------------------


def test_a_live_holder_is_busy_after_the_wait(leases: Leases, clock: Clock) -> None:
    leases.acquire("ticket", "s:K-1", timeout=0)
    start = clock.now
    with pytest.raises(StateError) as err:
        leases.acquire("ticket", "s:K-1", timeout=30)
    assert err.value.reason == "busy"
    assert 30 <= clock.now - start < 31


def test_the_timeout_reason_is_the_callers(leases: Leases) -> None:
    leases.acquire("ticket", "s:K-1", timeout=0)
    with pytest.raises(StateError) as err:
        leases.acquire("ticket", "s:K-1", timeout=1, timeout_reason="lease_timeout")
    assert err.value.reason == "lease_timeout"


def test_a_live_holder_is_not_taken_over_however_old_the_lease(
    leases: Leases, clock: Clock
) -> None:
    leases.acquire("ticket", "s:K-1", timeout=0)
    clock.now += 100 * 24 * 3600
    with pytest.raises(StateError) as err:
        leases.acquire("ticket", "s:K-1", timeout=0)
    assert err.value.reason == "busy"
    info = leases.info("ticket", "s:K-1")
    assert info is not None and info.alive and info.generation == 1


def test_a_wait_succeeds_when_the_holder_releases_meanwhile(
    store: Store, probe: FakeProbe, clock: Clock
) -> None:
    first = Leases(store, probe, clock=clock, sleep=clock.sleep).acquire("ticket", "k", timeout=0)

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        first.release()

    second = Leases(store, probe, clock=clock, sleep=sleep).acquire("ticket", "k", timeout=5)
    assert second.generation == 1


# --- a dead holder is replaced ----------------------------------------------------------------


def test_a_gone_pid_is_taken_over(store: Store, leases: Leases) -> None:
    put_row(store, pid=424242, start="7")
    lease = leases.acquire("ticket", "s:K-1", timeout=0)
    info = leases.info("ticket", "s:K-1")
    assert info is not None and info.pid == os.getpid() and info.generation == 2
    assert lease.generation == 2


def test_pid_reuse_with_a_different_start_time_is_taken_over(
    store: Store, leases: Leases, probe: FakeProbe
) -> None:
    probe.alive[424242] = "8"
    put_row(store, pid=424242, start="7")
    leases.acquire("ticket", "s:K-1", timeout=0)


def test_the_same_pid_and_start_is_alive(store: Store, leases: Leases, probe: FakeProbe) -> None:
    probe.alive[424242] = "7"
    put_row(store, pid=424242, start="7")
    with pytest.raises(StateError) as err:
        leases.acquire("ticket", "s:K-1", timeout=0)
    assert err.value.reason == "busy"


def test_a_different_boot_id_is_dead_even_when_pid_and_start_match(
    store: Store, leases: Leases, probe: FakeProbe
) -> None:
    probe.alive[424242] = "7"
    put_row(store, pid=424242, start="7", boot="boot-0")
    leases.acquire("ticket", "s:K-1", timeout=0)


def test_the_old_holder_loses_its_lease_to_a_takeover(
    store: Store, leases: Leases, probe: FakeProbe
) -> None:
    old = leases.acquire("ticket", "s:K-1", timeout=0)
    # The recorded holder dies: its PID now belongs to a process with another start time.
    probe.alive[os.getpid()] = "999"
    new = leases.acquire("ticket", "s:K-1", timeout=0)
    assert new.generation == 2
    with pytest.raises(StateError) as err, store.transaction(old):
        pass
    assert err.value.reason == "lease_lost"
    old.release()  # must not remove the new holder's row
    assert leases.info("ticket", "s:K-1") is not None
    with store.transaction(new):
        pass


# --- lease checks in transactions --------------------------------------------------------------


def test_a_transaction_checks_its_leases_and_rolls_back_a_lost_one(
    store: Store, leases: Leases
) -> None:
    lease = leases.acquire("ticket", "s:K-1", timeout=0)
    with store.transaction(lease) as conn:
        conn.execute("INSERT INTO meta(key, value) VALUES ('x', '1')")
    lease.release()
    with pytest.raises(StateError) as err, store.transaction(lease) as conn:
        conn.execute("INSERT INTO meta(key, value) VALUES ('y', '1')")
    assert err.value.reason == "lease_lost"
    assert store.meta("y") is None
    assert store.meta("x") == "1"


# --- reporting a long-held lease ----------------------------------------------------------------


def test_age_and_the_four_times_rule(leases: Leases, clock: Clock) -> None:
    leases.acquire("ticket", "s:K-1", timeout=0)
    clock.now += 4 * ORPHAN
    info = leases.info("ticket", "s:K-1")
    assert info is not None
    assert info.age_s == 4 * ORPHAN
    assert not leases.held_too_long(info, ORPHAN)
    clock.now += 1
    info = leases.info("ticket", "s:K-1")
    assert info is not None and leases.held_too_long(info, ORPHAN)
    # Reported, never taken.
    with pytest.raises(StateError):
        leases.acquire("ticket", "s:K-1", timeout=0)


def test_a_dead_holder_is_not_reported_as_held_long(
    store: Store, leases: Leases, clock: Clock
) -> None:
    put_row(store, pid=424242, start="7")
    clock.now += 100 * ORPHAN
    info = leases.info("ticket", "s:K-1")
    assert info is not None and not info.alive
    assert not leases.held_too_long(info, ORPHAN)


# --- the sync lease and sync_rerun ----------------------------------------------------------------


def test_second_sync_returns_none_and_sets_the_rerun_flag(leases: Leases, store: Store) -> None:
    first = leases.acquire_sync()
    assert first is not None
    assert leases.acquire_sync() is None
    assert store.meta("sync_rerun") == "1"
    assert first.release_sync() is True
    assert store.meta("sync_rerun") == "0"
    assert leases.info("sync", "") is None


def test_release_without_a_second_sync_reports_no_rerun(leases: Leases) -> None:
    first = leases.acquire_sync()
    assert first is not None
    assert first.release_sync() is False


def test_a_stale_rerun_flag_is_cleared_when_the_lease_is_taken(
    leases: Leases, store: Store
) -> None:
    with store.transaction() as conn:
        conn.execute("UPDATE meta SET value = '1' WHERE key = 'sync_rerun'")
    first = leases.acquire_sync()
    assert first is not None
    assert first.release_sync() is False


def test_sync_lease_of_a_dead_holder_is_taken_without_setting_the_flag(
    store: Store, leases: Leases
) -> None:
    put_row(store, kind="sync", key="", pid=424242, start="7")
    lease = leases.acquire_sync()
    assert lease is not None
    assert store.meta("sync_rerun") == "0"


def test_release_sync_of_a_lost_lease_raises(leases: Leases, probe: FakeProbe) -> None:
    first = leases.acquire_sync()
    assert first is not None
    probe.alive[os.getpid()] = "999"
    assert leases.acquire_sync() is not None
    with pytest.raises(StateError) as err:
        first.release_sync()
    assert err.value.reason == "lease_lost"


# --- the real probe ------------------------------------------------------------------------


def test_proc_start_parsing_survives_odd_command_names() -> None:
    stat_line = "123 (we ) ird (name) S 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 424242 1 2"
    assert read_proc_start(stat_line) == "424242"
    assert read_proc_start("garbage") is None
    assert read_proc_start("1 (x) Z " + " ".join(["0"] * 30)) is None  # zombie


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="needs /proc")
def test_the_real_probe_sees_this_process_and_not_a_gone_one() -> None:
    probe = ProcessProbe()
    mine = probe.start_of(os.getpid())
    assert mine is not None and mine == probe.start_of(os.getpid())
    assert probe.boot_id()
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    pid = child.pid
    try:
        child.wait(timeout=30)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
    assert probe.start_of(pid) is None


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="needs /proc")
def test_real_process_holder_is_alive_until_it_dies(tmp_path: Path, store: Store) -> None:
    """A lease held by a real child process: refused while it lives, taken over after the exact
    child (the recorded Popen) is stopped."""
    script = (
        "import sys\nfrom pathlib import Path\n"
        "from ticket_work.store import Store\n"
        "from ticket_work.leases import Leases\n"
        "s = Store.open('h', state_dir=Path(sys.argv[1]))\n"
        "Leases(s).acquire('ticket', 's:K-1', timeout=0)\n"
        "print('held', flush=True)\n"
        "sys.stdin.read()\n"
    )
    child = subprocess.Popen(
        [sys.executable, "-I", "-c", script, str(tmp_path / "s")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env=isolated_env(tmp_path),
    )
    try:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "held"
        mine = Leases(store)
        with pytest.raises(StateError) as err:
            mine.acquire("ticket", "s:K-1", timeout=0)
        assert err.value.reason == "busy"
        info = mine.info("ticket", "s:K-1")
        assert info is not None and info.pid == child.pid and info.alive
    finally:
        child.kill()
        child.wait(timeout=30)
    lease = mine.acquire("ticket", "s:K-1", timeout=0)
    assert isinstance(lease, Lease) and lease.generation == 2
