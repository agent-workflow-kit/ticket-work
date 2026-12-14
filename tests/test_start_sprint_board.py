"""Sprint board discovery at ``start`` (#48): ticketctl derives the board when none is configured, a
configured ``sprint_board`` always wins, and the lower board failures are refused with a message
that names the setting."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.autofix import claims, released, run_auto
from tests.fakes import FakeTools
from tests.startfix import StartEnv, make_env
from tests.test_start_apply import SPRINT_STARTED

NO_SECRET_HINT = "boards.main.sprint_board"


def sprint_env(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    *,
    sprint_board: str | None,
) -> StartEnv:
    env = make_env(
        monkeypatch, fakes, tmp_path, started=SPRINT_STARTED.replace("sprint: 7", "sprint: open"),
        sprint_board=sprint_board,
    )  # fmt: skip
    env.prime(sprint=True)
    return env


def sprint_add_argv(env: StartEnv) -> tuple[str, ...]:
    return env.calls("ticketctl", "sprint", "add")[0].argv


def test_no_configured_board_leaves_the_choice_to_ticketctl(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = sprint_env(monkeypatch, fakes, tmp_path, sprint_board=None)
    code, _ = env.start(capsys, "main:DEMO-2")
    assert code == 0
    assert "--board" not in sprint_add_argv(env)


def test_a_configured_board_is_always_passed(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = sprint_env(monkeypatch, fakes, tmp_path, sprint_board="Team Board")
    code, _ = env.start(capsys, "main:DEMO-2")
    assert code == 0
    argv = sprint_add_argv(env)
    assert argv[argv.index("--board") + 1] == "Team Board"


def refuse(
    env: StartEnv, capsys: pytest.CaptureFixture[str], exit_code: int, code: str, **fields: Any
) -> dict[str, Any]:
    env.fakes.fail_error(
        "ticketctl",
        exit_code,
        code,
        "board lookup",
        "sprint add",
        argv_has=("--dry-run",),
        first=True,
        **fields,
    )
    result, out = env.start(capsys, "main:DEMO-2")
    assert result == 12  # a configuration problem, never ticket-work's exit 10 (no such ticket)
    return out["error"]


def test_an_ambiguous_board_is_refused_naming_the_setting(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = sprint_env(monkeypatch, fakes, tmp_path, sprint_board=None)
    err = refuse(env, capsys, 21, "ambiguous_board", details={"candidates": ["1 (A)", "2 (B)"]})
    assert (err["code"], err["lower_code"]) == ("lower_failed", "ambiguous_board")
    assert NO_SECRET_HINT in err["message"] and "several" in err["message"]
    assert err["lower_error"]["details"]["candidates"] == ["1 (A)", "2 (B)"]
    assert env.calls("ticketctl", "sprint", "add")[0].argv.count("--dry-run") == 1
    assert [c for c in env.calls("ticketctl", "sprint", "add") if "--yes" in c.argv] == []


def test_a_configured_ambiguous_board_name_asks_for_the_id(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = sprint_env(monkeypatch, fakes, tmp_path, sprint_board="Team")
    err = refuse(env, capsys, 21, "ambiguous_board")
    assert NO_SECRET_HINT in err["message"] and "board id" in err["message"]


def test_no_board_is_not_the_ticket_not_found(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = sprint_env(monkeypatch, fakes, tmp_path, sprint_board=None)
    err = refuse(env, capsys, 10, "not_found", details={"option": "board"})
    assert err["code"] == "lower_failed" and err["lower_code"] == "not_found"
    assert NO_SECRET_HINT in err["message"] and "no board" in err["message"]


def test_an_incomplete_lookup_fails_closed_and_is_never_retried(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = sprint_env(monkeypatch, fakes, tmp_path, sprint_board=None)
    err = refuse(env, capsys, 12, "lookup_incomplete")
    assert err["code"] == "lower_failed" and err["lower_code"] == "lookup_incomplete"
    assert NO_SECRET_HINT in err["message"]
    assert len(env.calls("ticketctl", "sprint", "add")) == 1  # no second attempt, nothing written


def test_other_lower_errors_keep_their_own_message(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = sprint_env(monkeypatch, fakes, tmp_path, sprint_board=None)
    err = refuse(env, capsys, 21, "ambiguous_sprint", details={"candidates": ["7", "8"]})
    assert NO_SECRET_HINT not in err["message"]


def test_a_kanban_board_is_refused_naming_the_setting(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = sprint_env(monkeypatch, fakes, tmp_path, sprint_board="Kanban")
    err = refuse(
        env, capsys, 22, "invalid_request", reason="invalid_value", details={"option": "board"}
    )
    assert err["code"] == "lower_failed" and NO_SECRET_HINT in err["message"]
    assert "sprints" in err["message"] and "kanban" in err["message"]
    assert len(env.calls("ticketctl", "sprint", "add")) == 1


def test_an_invalid_value_of_another_option_keeps_its_own_message(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = sprint_env(monkeypatch, fakes, tmp_path, sprint_board=None)
    err = refuse(
        env, capsys, 22, "invalid_request", reason="invalid_value", details={"option": "sprint"}
    )
    assert NO_SECRET_HINT not in err["message"]


def test_auto_a_missing_board_releases_the_claim_failed_and_exhausts_the_scan(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = sprint_env(monkeypatch, fakes, tmp_path, sprint_board=None)
    claims(env, "DEMO-2", then_empty=True)
    fakes.fail_error(
        "ticketctl",
        10,
        "not_found",
        "no board",
        "sprint add",
        argv_has=("--dry-run",),
        first=True,
        details={"option": "board"},
    )
    code, out = run_auto(env, capsys)
    assert code == 22 and out["reason"] == "scan_exhausted"
    assert out["refused"][0]["reason"] == "lower_failed"
    (release,) = released(env)
    assert "DEMO-2" in release and "--failed" in release
