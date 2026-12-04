"""audit.jsonl and log.jsonl writers (docs/interface.md, Audit and log)."""

from __future__ import annotations

import json
import multiprocessing
import os
import re
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from tests.helpers import SCHEMAS_DIR, assert_golden, validate_against
from ticket_work import audit
from ticket_work.audit import Attempt, StateError, append_audit, append_log
from ticket_work.statedir import state_dir_path

NOW = datetime(2026, 12, 4, 10, 30, 15, 999999, tzinfo=UTC)
SHA = "a" * 64
ACTIONS = (
    "transition",
    "sprint_add",
    "comment",
    "restore",
    "link",
    "unlink",
    "launch",
    "resume",
    "teardown",
    "pending_confirm",
    "pending_reject",
    "pending_expire",
)


@pytest.fixture
def state(tmp_path: Path) -> Path:
    return tmp_path / "state"


def _record(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "attempt_id": "at-abcdefgh23456723",
        "actor": "human:me",
        "decision_id": ["d-1"],
        "target": "site1:PROJ-1",
        "action": "transition",
        "inputs": {"work_id": "site1:PROJ-1", "event": "pr_merged", "plan_sha256": SHA},
        "result": "attempted",
        "changed": None,
    }
    base.update(over)
    return base


def _lines(state: Path, name: str = "audit.jsonl") -> list[dict[str, Any]]:
    text = (state / name).read_text(encoding="ascii")
    assert text.endswith("\n")
    return [json.loads(line) for line in text.splitlines()]


# --- audit ---------------------------------------------------------------------------------


def test_first_record_gets_header_and_validates(state: Path) -> None:
    written = append_audit(state, _record(), now=NOW)
    assert written["v"] == 1
    assert written["seq"] == 1
    assert written["ts"] == "2026-12-04T10:30:15Z"
    (line,) = _lines(state)
    assert line == written
    validate_against("audit.json", line)


def test_seq_increments_and_keys_follow_schema_order(state: Path) -> None:
    append_audit(state, _record(), now=NOW)
    append_audit(state, _record(result="ok", changed=True), now=NOW)
    first, second = _lines(state)
    assert (first["seq"], second["seq"]) == (1, 2)
    assert list(first)[:4] == ["v", "seq", "ts", "attempt_id"]


def test_file_and_directory_modes(state: Path) -> None:
    append_audit(state, _record(), now=NOW)
    assert stat.S_IMODE(state.stat().st_mode) == 0o700
    assert stat.S_IMODE((state / "audit.jsonl").stat().st_mode) == 0o600


def test_output_is_ascii_only_and_one_line_each(state: Path) -> None:
    append_audit(state, _record(inputs={"pr_id": "pré‮\n#1"}), now=NOW)
    raw = (state / "audit.jsonl").read_bytes()
    raw.decode("ascii")
    assert raw.count(b"\n") == 1
    (line,) = _lines(state)
    assert line["inputs"]["pr_id"] == "pr\u00e9<U+202E> #1"


@pytest.mark.parametrize(
    "bad",
    [
        {"extra": 1},
        {"actor": "robot"},
        {"actor": "human:me\n"},
        {"action": "push"},
        {"result": "done"},
        {"attempt_id": "short"},
        {"decision_id": ["x"] * 17},
        {"inputs": {"surprise": 1}},
        {"inputs": {"plan_sha256": "A" * 64}},
        {"inputs": {"pr_id": ""}},
        {"inputs": {"pr_id": "x" * 257}},
        {"reason": "Not Snake"},
        {"target": "has space"},
        {"changed": "yes"},
        {"v": 2},
        {"seq": 5},
        {"ts": "2026-01-01T00:00:00Z"},
    ],
    ids=lambda b: json.dumps(b)[:30],
)
def test_invalid_records_are_refused_and_nothing_is_written(
    state: Path, bad: dict[str, Any]
) -> None:
    with pytest.raises(StateError) as info:
        append_audit(state, _record(**bad), now=NOW)
    assert info.value.reason == "record_invalid"
    assert not (state / "audit.jsonl").exists() or (state / "audit.jsonl").read_bytes() == b""


def test_missing_required_field_is_refused(state: Path) -> None:
    record = _record()
    del record["actor"]
    with pytest.raises(StateError):
        append_audit(state, record, now=NOW)


def test_error_message_never_carries_the_value(state: Path) -> None:
    secret = "SECRET VALUE 123"
    with pytest.raises(StateError) as info:
        append_audit(state, _record(actor=secret), now=NOW)
    assert secret not in str(info.value)
    assert "actor" in str(info.value)


def test_oversized_record_is_refused(state: Path) -> None:
    with pytest.raises(StateError):
        append_audit(state, _record(inputs={"pr_id": "x" * 100_000}), now=NOW)


def test_hostile_structures_are_refused_not_crashed(state: Path) -> None:
    deep: Any = "x"
    for _ in range(5000):
        deep = [deep]
    for bad in (_record(inputs=deep), _record(inputs={"pr_id": float("nan")}), _record(inputs=5)):
        with pytest.raises(StateError):
            append_audit(state, bad, now=NOW)


def test_torn_tail_is_not_joined_to_the_next_record(state: Path) -> None:
    append_audit(state, _record(), now=NOW)
    with (state / "audit.jsonl").open("ab") as fh:
        fh.write(b'{"v":1,"seq":99,"ts"')  # a crash mid-line, no newline
    written = append_audit(state, _record(result="ok", changed=False), now=NOW)
    assert written["seq"] == 2  # the torn line is not a record
    raw = (state / "audit.jsonl").read_bytes().split(b"\n")
    assert raw[1] == b'{"v":1,"seq":99,"ts"'
    assert json.loads(raw[2])["seq"] == 2


def test_garbage_last_line_falls_back_to_scanning_for_the_highest_seq(state: Path) -> None:
    for _ in range(3):
        append_audit(state, _record(), now=NOW)
    with (state / "audit.jsonl").open("ab") as fh:
        fh.write(b"not json\n")
    assert append_audit(state, _record(), now=NOW)["seq"] == 4


def test_last_line_with_bad_seq_types_falls_back(state: Path) -> None:
    append_audit(state, _record(), now=NOW)
    with (state / "audit.jsonl").open("ab") as fh:
        fh.write(b'{"seq":true}\n{"seq":-3}\n{"seq":"9"}\n[1]\n')
    assert append_audit(state, _record(), now=NOW)["seq"] == 2


def test_very_long_tail_line_is_handled(state: Path) -> None:
    append_audit(state, _record(), now=NOW)
    with (state / "audit.jsonl").open("ab") as fh:
        fh.write(b"x" * 200_000 + b"\n")
    assert append_audit(state, _record(), now=NOW)["seq"] == 2


def test_seq_exhaustion_is_an_error(state: Path) -> None:
    append_audit(state, _record(), now=NOW)
    with (state / "audit.jsonl").open("ab") as fh:
        fh.write(json.dumps({"v": 1, "seq": 2**53}).encode() + b"\n")
    with pytest.raises(StateError):
        append_audit(state, _record(), now=NOW)


def _worker(args: tuple[str, int]) -> None:
    path, n = args
    for _ in range(n):
        append_audit(Path(path), _record(), now=NOW)


def test_concurrent_writers_never_duplicate_or_tear(state: Path) -> None:
    append_audit(state, _record(), now=NOW)
    ctx = multiprocessing.get_context("spawn")
    with ctx.Pool(4) as pool:
        pool.map(_worker, [(str(state), 15)] * 4)
    seqs = [r["seq"] for r in _lines(state)]
    assert seqs == list(range(1, 62))


def test_lock_timeout(state: Path) -> None:
    import fcntl

    append_audit(state, _record(), now=NOW)
    fd = os.open(state / "audit.jsonl", os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        with pytest.raises(StateError) as info:
            append_audit(state, _record(), now=NOW, lock_timeout=0.05)
        assert info.value.reason == "lock_timeout"
    finally:
        os.close(fd)
    assert append_audit(state, _record(), now=NOW)["seq"] == 2


def test_attempted_record_is_synced(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []
    real = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (calls.append(fd), real(fd))[1])
    append_audit(state, _record(), now=NOW)
    assert len(calls) == 2  # the file and, for a new file, its directory
    calls.clear()
    append_audit(state, _record(result="ok", changed=True), now=NOW)
    assert calls == []


def test_failed_sync_of_an_attempted_record_is_an_error(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(fd: int) -> None:
        raise OSError("disk")

    monkeypatch.setattr(os, "fsync", boom)
    with pytest.raises(StateError) as info:
        append_audit(state, _record(), now=NOW)
    assert info.value.reason == "state_io"


def test_symlinked_audit_file_is_refused(state: Path, tmp_path: Path) -> None:
    state.mkdir(mode=0o700)
    target = tmp_path / "elsewhere"
    target.write_text("")
    (state / "audit.jsonl").symlink_to(target)
    with pytest.raises(StateError):
        append_audit(state, _record(), now=NOW)
    assert target.read_text() == ""


# --- state directory -----------------------------------------------------------------------


def test_symlinked_state_dir_is_unsafe(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(StateError) as info:
        append_audit(link, _record(), now=NOW)
    assert info.value.reason == "unsafe_state_dir"


@pytest.mark.parametrize("mode", [0o770, 0o702, 0o777])
def test_group_or_world_writable_state_dir_is_unsafe(state: Path, mode: int) -> None:
    state.mkdir()
    state.chmod(mode)
    with pytest.raises(StateError) as info:
        append_audit(state, _record(), now=NOW)
    assert info.value.reason == "unsafe_state_dir"


def test_state_dir_path_uses_xdg_state_home_only_when_absolute(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert state_dir_path({"XDG_STATE_HOME": str(tmp_path)}) == tmp_path / "ticket-work"
    for bad in ("", "relative/dir"):
        path = state_dir_path({"XDG_STATE_HOME": bad})
        assert path.parts[-3:] == (".local", "state", "ticket-work")
    assert state_dir_path({}).parts[-3:] == (".local", "state", "ticket-work")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "x"))
    assert state_dir_path() == tmp_path / "x" / "ticket-work"


# --- attempt pairs -------------------------------------------------------------------------


def test_attempt_pair_shares_attempt_id_and_validates(state: Path) -> None:
    attempt = Attempt.begin(
        state,
        actor="auto:cron",
        decision_id=["d-1"],
        target="s:K-1",
        action="comment",
        inputs={"work_id": "s:K-1"},
        now=NOW,
    )
    done = attempt.finish("ok", changed=True, now=NOW)
    first, second = _lines(state)
    assert first["result"] == "attempted" and first["changed"] is None
    assert second == done
    assert first["attempt_id"] == second["attempt_id"] == attempt.attempt_id
    for line in (first, second):
        validate_against("audit.json", line)


def test_attempt_outcome_rules(state: Path) -> None:
    def begin() -> Attempt:
        return Attempt.begin(
            state,
            actor="auto:cron",
            decision_id=[],
            target="s:K-1",
            action="launch",
            inputs={},
            now=NOW,
        )

    attempt = begin()
    with pytest.raises(StateError):
        attempt.finish("attempted", changed=None)
    with pytest.raises(StateError):
        attempt.finish("ok", changed=None)
    with pytest.raises(StateError):
        attempt.finish("unknown", changed=True)
    attempt.finish("unknown", changed=None, reason="timeout", now=NOW)
    with pytest.raises(StateError):
        attempt.finish("ok", changed=True)
    other = begin()
    other.finish("failed", changed=False, reason="not_linkable", now=NOW)
    with pytest.raises(StateError):
        begin().finish("failed", changed=False, reason="Bad Reason")


def test_failed_begin_raises_so_the_caller_refuses_the_write(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("")
    with pytest.raises(StateError):
        Attempt.begin(
            blocker / "state",
            actor="auto:cron",
            decision_id=[],
            target="s:K-1",
            action="launch",
            inputs={},
        )


def test_attempt_ids_are_unique_and_valid() -> None:
    ids = {audit.new_attempt_id() for _ in range(200)}
    assert len(ids) == 200
    pattern = re.compile(r"^[A-Za-z0-9._-]{8,64}$")
    assert all(pattern.fullmatch(value) for value in ids)


def test_golden_audit_pairs_for_every_action(state: Path) -> None:
    for i, action in enumerate(ACTIONS):
        attempt = Attempt.begin(
            state,
            actor="human:me",
            decision_id=["gate-1"],
            target="site1:PROJ-1",
            action=action,
            inputs={
                "work_id": "site1:PROJ-1",
                "event": "pr_merged",
                "rule": "landed",
                "plan_sha256": {"transition": SHA},
                "pr_id": "github.com/o/r#7",
                "pending_id": "pd-abcdefgh",
                "lower_attempt_id": "lower-attempt-1",
            },
            attempt_id=f"at-golden{i:02d}",
            now=NOW,
        )
        attempt.finish("ok", changed=True, now=NOW)
    text = (state / "audit.jsonl").read_text(encoding="ascii")
    for line in text.splitlines():
        validate_against("audit.json", json.loads(line))
    assert_golden("audit/every-action.jsonl", text)


# --- log -----------------------------------------------------------------------------------

LOG_RECORDS: list[dict[str, Any]] = [
    {
        "event": "start",
        "actor": "human:me",
        "decision_ids": [],
        "work_id": "s:K-1",
        "key": "K-1",
        "site": "s",
        "board": "main",
        "outcome": "started",
        "reason": None,
        "duration_ms": 12,
    },
    {
        "event": "resume",
        "actor": "human:me",
        "decision_ids": [],
        "work_id": "s:K-1",
        "outcome": "enqueued",
    },
    {
        "event": "sync",
        "level": "warn",
        "actor": "auto:cron",
        "decision_ids": ["d"],
        "already_running": False,
        "partial": True,
        "items": 3,
        "claims_released": 0,
        "duration_ms": 900,
        "error_code": "partial_results",
    },
    {
        "event": "stop",
        "actor": "human:me",
        "decision_ids": [],
        "work_id": "s:K-1",
        "outcome": "stopped",
    },
    {
        "event": "link",
        "actor": "human:me",
        "decision_ids": [],
        "work_id": "s:K-1",
        "pr_id": "p1",
        "tier": "manual",
        "link_state": "linked",
        "change": "linked",
    },
    {
        "event": "status_event",
        "actor": "auto:cron",
        "decision_ids": [],
        "work_id": "s:K-1",
        "name": "pr_merged",
        "event_key": "p1:merged",
        "outcome": "applied",
    },
    {
        "event": "pending",
        "actor": "auto:cron",
        "decision_ids": [],
        "work_id": "s:K-1",
        "pending_id": "pd-abcdefgh",
        "action": "transition",
        "status": "open",
    },
    {
        "event": "restore",
        "actor": "auto:cron",
        "decision_ids": [],
        "work_id": "s:K-1",
        "restore_state": "done",
    },
    {
        "event": "teardown",
        "actor": "auto:cron",
        "decision_ids": [],
        "work_id": "s:K-1",
        "outcome": "refused",
        "reason": "dirty_worktree",
    },
    {
        "event": "attention",
        "actor": "auto:cron",
        "decision_ids": [],
        "work_id": "s:K-1",
        "reason": "pr_idle",
        "state": "set",
    },
    {
        "event": "job",
        "actor": "auto:ticket-work",
        "decision_ids": ["start-by:human:me"],
        "work_id": "s:K-1",
        "outcome": "done",
        "exit": 0,
    },
    {
        "event": "hook",
        "actor": "auto:cron",
        "decision_ids": [],
        "hook": "post-status",
        "event_id": "ev-12345678",
        "exit": 0,
        "timed_out": False,
    },
]


def test_golden_log_record_for_every_event(state: Path) -> None:
    for record in LOG_RECORDS:
        assert append_log(state, record, now=NOW) is None
    text = (state / "log.jsonl").read_text(encoding="ascii")
    lines = [json.loads(x) for x in text.splitlines()]
    assert [x["seq"] for x in lines] == list(range(1, len(LOG_RECORDS) + 1))
    for line in lines:
        validate_against("log.json", line)
    assert list(lines[0])[:3] == ["event", "v", "seq"]
    assert_golden("log/every-event.jsonl", text)
    assert (state / "log.jsonl").stat().st_mode & 0o777 == 0o600
    assert not (state / "audit.jsonl").exists()


def test_log_covers_every_schema_event() -> None:
    schema = json.loads((SCHEMAS_DIR / "log.json").read_text(encoding="utf-8"))
    events = {b["properties"]["event"]["const"] for b in schema["oneOf"]}
    assert events == {r["event"] for r in LOG_RECORDS}


def test_invalid_log_record_warns_and_never_raises(state: Path) -> None:
    warnings: list[str] = []
    secret = "SECRET VALUE 123"
    bad = {**LOG_RECORDS[1], "work_id": secret}
    message = append_log(state, bad, warn=warnings.append, now=NOW)
    assert message is not None
    assert warnings == [message]
    assert secret not in message
    assert not (state / "log.jsonl").exists()
    unknown = {"event": "nonsense"}
    assert append_log(state, unknown, warn=warnings.append) is not None


def test_log_failure_on_unwritable_state_dir_warns(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("")
    warnings: list[str] = []
    assert append_log(blocker / "s", LOG_RECORDS[1], warn=warnings.append) is not None
    assert len(warnings) == 1


def test_default_warning_goes_to_stderr(state: Path, capsys: pytest.CaptureFixture[str]) -> None:
    append_log(state, {"event": "nonsense"})
    err = capsys.readouterr().err
    assert err.startswith("warning: the log was not written")
    assert err.count("\n") == 1


def test_log_seq_is_independent_of_audit_seq(state: Path) -> None:
    append_audit(state, _record(), now=NOW)
    append_audit(state, _record(), now=NOW)
    append_log(state, LOG_RECORDS[1], now=NOW)
    assert _lines(state, "log.jsonl")[0]["seq"] == 1
