"""Records that a child process reads cannot expire because the test clock is frozen in the past.

The tests freeze the clock of the process under test (``startfix.NOW``), but a child process
(``StartEnv.child``, ``stopfix.child``, any ``subprocess``) runs with the real clock. A pending
record written with a short expiry from the frozen clock expires once the real date passes it, and
the test then fails on a date, not on a change (#110, #113)."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests.fakes import FakeTools
from tests.startfix import NOW, WORK_ID
from tests.stopfix import open_record, stop_env
from ticket_work import durations

TESTS = Path(__file__).parent
MIN_DAYS = 365  # a record read by a child process outlives the real clock by at least a year
CHILD_USE = re.compile(r"subprocess|\.child\(")
SHORT_EXPIRY = re.compile(r"expires_in=timedelta\(days=(\d+)\)")


def test_a_file_that_runs_a_child_process_writes_no_short_expiry() -> None:
    offenders: list[str] = []
    for path in sorted(TESTS.glob("*.py")):
        if path.name == Path(__file__).name:
            continue
        text = path.read_text(encoding="utf-8")
        if CHILD_USE.search(text) is None:
            continue
        for match in SHORT_EXPIRY.finditer(text):
            if int(match.group(1)) < MIN_DAYS:
                line = text.count("\n", 0, match.start()) + 1
                offenders.append(f"{path.name}:{line}: {match.group(0)}")
    assert offenders == [], (
        "a pending record with a short expiry from the frozen test clock expires for a child "
        "process that uses the real clock; use stopfix.FAR_EXPIRY: " + ", ".join(offenders)
    )


def test_the_stop_helper_record_outlives_the_real_clock(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = stop_env(monkeypatch, fakes, tmp_path)
    open_record(env, "launch", job_id="jb-aaaaaaaa")
    row = env.store.conn.execute(
        "SELECT created, expires FROM pending WHERE work_id = ?", (WORK_ID,)
    ).fetchone()
    assert row is not None
    created, expires = row[0], row[1]
    assert created == durations.format_ts(NOW)  # the test clock is the frozen one
    real_now = datetime.now(UTC)
    # the real clock may be well ahead of the frozen one; the record must outlive it anyway
    assert datetime.fromisoformat(expires) > real_now + timedelta(days=MIN_DAYS), expires
