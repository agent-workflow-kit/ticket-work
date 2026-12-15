"""``screen.run``: how the end of the screen becomes the exit code, with a stand-in for the app
(so it runs without Textual and without a terminal)."""

from __future__ import annotations

import json
import os
import signal
import sys
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from ticket_work.browse import preflight, screen
from ticket_work.browse.interrupt import Interrupt


def install_app(
    monkeypatch: pytest.MonkeyPatch, behavior: Callable[[Any], None], return_code: int | None = 0
) -> list[Any]:
    """Replace ``ticket_work.browse.app`` by a module whose app runs ``behavior(app)``."""
    made: list[Any] = []

    class StubApp:
        def __init__(self, interrupt: Interrupt, *, warning: str | None = None) -> None:
            self.interrupt = interrupt
            self.warning = warning
            self.return_code = return_code
            made.append(self)

        def run(self, **kwargs: Any) -> None:
            assert kwargs == {"mouse": False}  # no mouse reporting is switched on
            behavior(self)

    module = types.ModuleType("ticket_work.browse.app")
    module.BrowseApp = StubApp  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ticket_work.browse.app", module)
    return made


def plan(result_file: Path | None = None, warning: str | None = None) -> preflight.Plan:
    return preflight.Plan(
        context=None,  # type: ignore[arg-type]
        actor="human:me",
        config_path=None,
        decision_ids=[],
        verbose=False,
        quiet=False,
        focus=None,
        query=None,
        query_text=None,
        warning=warning,
        result_file=None if result_file is None else str(result_file),
    )


def test_a_normal_end_is_zero_and_writes_nothing_without_the_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    made = install_app(monkeypatch, lambda app: None)
    assert screen.run(plan(warning="w")) == 0
    assert made[0].warning == "w"
    assert list(tmp_path.iterdir()) == [tmp_path / "home"]


def test_a_normal_end_writes_the_result_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    install_app(monkeypatch, lambda app: None)
    target = tmp_path / "r.json"
    assert screen.run(plan(target)) == 0
    assert json.loads(target.read_text(encoding="utf-8")) == {"intent": "back", "selected": []}


@pytest.mark.parametrize(
    ("signum", "code"), [(signal.SIGHUP, 129), (signal.SIGINT, 130), (signal.SIGTERM, 143)]
)
def test_a_signal_is_its_code_and_nothing_is_printed_or_written(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    signum: signal.Signals,
    code: int,
) -> None:
    def behavior(app: Any) -> None:
        app.interrupt.received = int(signum)

    install_app(monkeypatch, behavior, return_code=0)
    target = tmp_path / "r.json"
    assert screen.run(plan(target)) == code
    assert not target.exists()
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""


def test_the_real_handlers_record_the_signal_and_are_restored() -> None:
    interrupt = Interrupt()
    before = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM)}
    with interrupt.installed():
        for signum in (signal.SIGTERM, signal.SIGHUP):
            signal.raise_signal(signum)
        assert interrupt.received == signal.SIGTERM  # the first one decides
        assert interrupt.exit_code == 143
    assert {s: signal.getsignal(s) for s in before} == before


def test_an_error_end_is_exit_1_with_one_line_and_no_result_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    install_app(monkeypatch, lambda app: None, return_code=1)
    target = tmp_path / "r.json"
    assert screen.run(plan(target)) == 1
    assert not target.exists()
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "error: internal" in err and "Traceback" not in err


def test_an_exception_is_exit_1_with_one_sanitized_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def behavior(app: Any) -> None:
        raise RuntimeError("boom \x1b[31m secret")

    install_app(monkeypatch, behavior)
    target = tmp_path / "r.json"
    assert screen.run(plan(target)) == 1
    assert not target.exists()
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "\x1b" not in err and "secret" not in err


def test_a_result_file_that_cannot_be_written_is_exit_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    install_app(monkeypatch, lambda app: None)
    target = tmp_path / "gone" / "r.json"
    assert screen.run(plan(target)) == 1
    err = capsys.readouterr().err
    assert err.startswith("ticket-work: error: internal (result_file): ")
    assert "the directory does not exist" in err and err.count("\n") == 1


def test_the_signals_are_blocked_while_the_result_file_is_written(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from ticket_work.browse import result

    install_app(monkeypatch, lambda app: None)
    guarded: set[int] = {signal.SIGHUP, signal.SIGINT, signal.SIGTERM}
    seen: list[set[int]] = []

    def fake_write(path: str, intent: str, selected: list[str]) -> None:
        seen.append(set(signal.pthread_sigmask(signal.SIG_BLOCK, [])))

    monkeypatch.setattr(result, "write", fake_write)
    assert screen.run(plan(tmp_path / "r.json")) == 0
    assert len(seen) == 1 and guarded <= seen[0]
    assert not guarded & set(signal.pthread_sigmask(signal.SIG_BLOCK, []))  # unblocked after


def test_the_signals_are_blocked_again_not_left_blocked_when_the_write_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    install_app(monkeypatch, lambda app: None)
    assert screen.run(plan(tmp_path / "gone" / "r.json")) == 1
    guarded: set[int] = {signal.SIGHUP, signal.SIGINT, signal.SIGTERM}
    assert not guarded & set(signal.pthread_sigmask(signal.SIG_BLOCK, []))


def test_columns_and_lines_are_not_given_to_the_app(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.setenv("LINES", "50")
    seen: list[tuple[str | None, str | None]] = []
    install_app(
        monkeypatch,
        lambda app: seen.append((os.environ.get("COLUMNS"), os.environ.get("LINES"))),
    )
    assert screen.run(plan()) == 0
    assert seen == [(None, None)]
    assert os.environ["COLUMNS"] == "200" and os.environ["LINES"] == "50"  # put back
