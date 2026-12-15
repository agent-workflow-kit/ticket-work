"""The refresh decision of ``browse`` (docs/design/browse-tui.md, Read path and refresh): a stat per
tick, a read only when the store changed or the 30-second backstop passed. Pure, with a fake clock
and a fake stat; runs without the extra."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from ticket_work.browse import refresh


class Stat:
    def __init__(self) -> None:
        self.calls = 0
        self.value: refresh.Signature = ((1, 1), None)

    def __call__(self) -> refresh.Signature:
        self.calls += 1
        return self.value


def test_an_idle_store_costs_a_stat_per_interval_and_no_read() -> None:
    stat = Stat()
    refresher = refresh.Refresher(5.0, stat)
    refresher.begin_read(0.0)
    decisions = [refresher.due(float(t)) for t in range(1, 30)]
    assert not any(decisions)  # nothing changed, backstop (30 s) not yet reached
    assert stat.calls == 1 + 5  # begin_read, then one per 5 s interval (5, 10, ..., 25)


def test_no_stat_between_intervals() -> None:
    stat = Stat()
    refresher = refresh.Refresher(5.0, stat)
    refresher.begin_read(0.0)
    for tick in (0.1, 0.2, 4.9):
        assert refresher.due(tick) is False
    assert stat.calls == 1


def test_a_change_of_the_database_or_the_wal_file_triggers_a_read() -> None:
    stat = Stat()
    refresher = refresh.Refresher(5.0, stat)
    refresher.begin_read(0.0)
    stat.value = ((2, 1), None)  # state.db changed
    assert refresher.due(5.0) is True
    refresher.begin_read(5.0)
    assert refresher.due(10.0) is False
    stat.value = ((2, 1), (7, 7))  # a wal file appeared
    assert refresher.due(15.0) is True
    refresher.begin_read(15.0)
    stat.value = ((2, 1), (8, 9))  # wal changed
    assert refresher.due(20.0) is True


def test_the_backstop_reads_after_thirty_seconds_without_a_change() -> None:
    stat = Stat()
    refresher = refresh.Refresher(5.0, stat)
    refresher.begin_read(0.0)
    assert [refresher.due(float(t)) for t in (5, 10, 15, 20, 25)] == [False] * 5
    assert refresher.due(30.0) is True
    refresher.begin_read(30.0)
    assert refresher.due(35.0) is False


def test_a_failed_read_is_retried_at_the_next_interval() -> None:
    refresher = refresh.Refresher(5.0, Stat())
    refresher.begin_read(0.0)
    refresher.read_failed()
    assert refresher.due(5.0) is True
    refresher.begin_read(5.0)
    refresher.read_succeeded()
    assert refresher.due(10.0) is False


def test_interval_none_turns_everything_off_but_a_forced_read() -> None:
    stat = Stat()
    refresher = refresh.Refresher(None, stat)
    refresher.begin_read(0.0)
    stat.value = ((9, 9), None)
    assert [refresher.due(float(t)) for t in (5, 31, 1000)] == [False] * 3
    assert refresher.enabled is False


def test_a_clock_that_goes_backwards_never_reads_by_itself() -> None:
    refresher = refresh.Refresher(5.0, Stat())
    refresher.begin_read(100.0)
    assert refresher.due(50.0) is False


@pytest.mark.parametrize(
    ("config", "seconds"),
    [(0, None), ("0s", None), ("5s", 5.0), ("1s", 1.0), ("1d", 86400.0), ("2m", 120.0)],
)
def test_interval_from_the_configuration(config: object, seconds: float | None) -> None:
    assert refresh.interval_seconds(config) == seconds


@pytest.mark.parametrize("bad", ["0.5s", "2d", "500ms", "soon", None, True, -1, 1.5, ""])
def test_a_value_outside_the_documented_range_is_off_never_fast(bad: object) -> None:
    assert refresh.interval_seconds(bad) is None


def test_the_signature_of_the_real_files(tmp_path: Path) -> None:
    assert refresh.stat_signature(tmp_path) == (None, None)
    (tmp_path / "state.db").write_bytes(b"x" * 10)
    db_only = refresh.stat_signature(tmp_path)
    assert db_only[0] is not None and db_only[1] is None
    (tmp_path / "state.db-wal").write_bytes(b"y" * 5)
    both = refresh.stat_signature(tmp_path)
    assert both[1] is not None and both != db_only
    os.utime(tmp_path / "state.db-wal", ns=(1, 2))
    assert refresh.stat_signature(tmp_path) != both
    assert refresh.stat_signature(tmp_path / "missing") == (None, None)
