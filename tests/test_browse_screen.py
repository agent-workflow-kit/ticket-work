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
from ticket_work.browse.model import Quit

ROWS: list[dict[str, Any]] = [{"id": "s:K-1"}]


def install_app(
    monkeypatch: pytest.MonkeyPatch, behavior: Callable[[Any], None], return_code: int | None = 0
) -> list[Any]:
    """Replace ``ticket_work.browse.app`` by a module whose app runs ``behavior(app)``."""
    made: list[Any] = []

    class StubApp:
        def __init__(
            self, interrupt: Interrupt, *, warning: str | None = None, **kwargs: Any
        ) -> None:
            self.interrupt = interrupt
            self.warning = warning
            self.kwargs = kwargs
            self.outcome: Quit | None = None
            self.return_code = return_code
            made.append(self)

        def shutdown_reads(self) -> bool:
            self.joined = True
            return True

        def run(self, **kwargs: Any) -> None:
            assert kwargs == {"mouse": False}  # no mouse reporting is switched on
            behavior(self)

    monkeypatch.setattr(
        screen.source,
        "read_snapshot",
        lambda context, parsed, **kw: screen.source.Snapshot(ROWS),
    )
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


def test_the_app_gets_the_rows_the_query_and_whether_there_is_a_result_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    made = install_app(monkeypatch, lambda app: None)
    assert screen.run(plan(tmp_path / "r.json")) == 0
    assert made[0].kwargs["snapshot"].rows == ROWS and made[0].kwargs["has_result_file"] is True
    assert made[0].kwargs["query_text"] is None
    made = install_app(monkeypatch, lambda app: None)
    assert screen.run(plan()) == 0
    assert made[0].kwargs["has_result_file"] is False


def test_open_writes_the_marked_ids_and_a_quit_writes_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def behavior(app: Any) -> None:
        app.outcome = Quit("open", ("s:K-1", "s:K-3"))

    install_app(monkeypatch, behavior)
    target = tmp_path / "r.json"
    assert screen.run(plan(target)) == 0
    assert json.loads(target.read_text(encoding="utf-8")) == {
        "intent": "open",
        "selected": ["s:K-1", "s:K-3"],
    }
    assert oct(target.stat().st_mode & 0o777) == "0o600"
    assert [p.name for p in tmp_path.iterdir() if p.name != "home"] == ["r.json"]


def test_open_with_a_signal_writes_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def behavior(app: Any) -> None:
        app.outcome = Quit("open", ("s:K-1",))
        app.interrupt.received = int(signal.SIGTERM)

    install_app(monkeypatch, behavior)
    target = tmp_path / "r.json"
    assert screen.run(plan(target)) == 143
    assert not target.exists()


def test_a_query_that_costs_too_much_is_a_warning_and_an_empty_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ticket_work import query

    made = install_app(monkeypatch, lambda app: None)

    reads: list[Any] = []

    def too_expensive(context: Any, parsed: Any, **kw: Any) -> Any:
        reads.append(parsed)
        if len(reads) == 1:  # the read with the query; the read without it succeeds
            raise query.QueryError("too_expensive", "the query costs too much\x1b[2J")
        return screen.source.Snapshot(ROWS, universe=ROWS)

    monkeypatch.setattr(screen.source, "read_snapshot", too_expensive)
    assert screen.run(plan()) == 0
    assert made[0].kwargs["snapshot"].rows == ROWS
    assert "not applied" in made[0].warning and "\x1b" not in made[0].warning


def test_a_failing_read_is_exit_1_internal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_app(monkeypatch, lambda app: None)

    def broken(context: Any, parsed: Any, **kw: Any) -> Any:
        raise OSError("disk \x1b[31m gone")

    monkeypatch.setattr(screen.source, "read_snapshot", broken)
    assert screen.run(plan()) == 1
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "\x1b" not in err


def test_every_exit_path_joins_the_read_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    def interrupted(app: Any) -> None:
        app.interrupt.received = int(signal.SIGTERM)

    def crashed(app: Any) -> None:
        raise RuntimeError("boom")

    for behavior, code in [(lambda app: None, 0), (interrupted, 143), (crashed, 1)]:
        made = install_app(monkeypatch, behavior)
        assert screen.run(plan()) == code
        assert made[0].joined is True


def test_the_app_gets_the_readers_the_interval_and_the_focus(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made = install_app(monkeypatch, lambda app: None)
    import dataclasses

    wanted = dataclasses.replace(plan(), focus="K-1", refresh_seconds=7.0)
    assert screen.run(wanted) == 0
    kwargs = made[0].kwargs
    assert kwargs["focus"] == "K-1" and kwargs["refresh_seconds"] == 7.0
    assert callable(kwargs["reader"]) and callable(kwargs["detail_reader"])
    assert callable(kwargs["stat"])


def test_a_costly_query_drops_focus_with_a_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    import dataclasses

    from ticket_work import query

    made = install_app(monkeypatch, lambda app: None)

    reads: list[Any] = []

    def too_expensive(context: Any, parsed: Any, **kw: Any) -> Any:
        reads.append(parsed)
        if len(reads) == 1:  # the read with the query; the read without it succeeds
            raise query.QueryError("too_expensive", "the query costs too much")
        return screen.source.Snapshot(ROWS, universe=ROWS)

    monkeypatch.setattr(screen.source, "read_snapshot", too_expensive)
    assert screen.run(dataclasses.replace(plan(), focus="K-1")) == 0
    assert made[0].kwargs["focus"] is None  # never resolved, so never left pending
    assert "--focus not applied: query failed" in made[0].warning
    assert "not applied" in made[0].warning.split(";")[0]


def test_without_focus_the_warning_does_not_mention_it(monkeypatch: pytest.MonkeyPatch) -> None:
    from ticket_work import query

    made = install_app(monkeypatch, lambda app: None)

    reads: list[Any] = []

    def too_expensive(context: Any, parsed: Any, **kw: Any) -> Any:
        reads.append(parsed)
        if len(reads) == 1:  # the read with the query; the read without it succeeds
            raise query.QueryError("too_expensive", "x")
        return screen.source.Snapshot(ROWS, universe=ROWS)

    monkeypatch.setattr(screen.source, "read_snapshot", too_expensive)
    assert screen.run(plan()) == 0
    assert "--focus" not in made[0].warning


@pytest.mark.parametrize(
    ("reason", "code", "text"),
    [
        ("schema_newer", 12, "schema_newer"),
        ("unsafe_state_dir", 12, "unsafe_state_dir"),
        ("busy", 20, "busy"),
    ],
)
def test_a_first_read_state_error_is_the_start_up_exit_of_list(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    reason: str,
    code: int,
    text: str,
) -> None:
    from ticket_work import cli
    from ticket_work.statedir import StateError

    install_app(monkeypatch, lambda app: None)

    def newer(context: Any, parsed: Any, **kw: Any) -> Any:
        raise StateError(reason, "the store says no")

    monkeypatch.setattr(screen.source, "read_snapshot", newer)
    monkeypatch.setattr(cli.browse_preflight, "prepare", lambda args: plan())
    assert cli.main(["browse"]) == code
    err = capsys.readouterr().err
    assert text in err and "the screen failed" not in err


def test_a_thread_that_does_not_end_is_reported_after_the_screen(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_app(monkeypatch, lambda app: None)
    stub = sys.modules["ticket_work.browse.app"].BrowseApp
    monkeypatch.setattr(stub, "shutdown_reads", lambda self: False)
    assert screen.run(plan()) == 0  # the exit code does not change
    err = capsys.readouterr().err
    assert (
        err.count("\n") == 1 and f"did not end within {screen.reads.JOIN_SECONDS:g} seconds" in err
    )


def test_a_joined_worker_prints_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_app(monkeypatch, lambda app: None)
    assert screen.run(plan()) == 0
    assert capsys.readouterr().err == ""


def test_the_reader_reads_the_retention_setting_and_no_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made = install_app(monkeypatch, lambda app: None)
    seen: list[tuple[Any, Any]] = []

    def record(context: Any, parsed: Any, **kw: Any) -> Any:
        seen.append((parsed, kw.get("all_items")))
        return screen.source.Snapshot(ROWS)

    monkeypatch.setattr(screen.source, "read_snapshot", record)
    assert screen.run(plan()) == 0
    kwargs = made[0].kwargs
    settings = kwargs["settings"]
    assert settings.all_items is False
    kwargs["reader"]()
    settings.all_items = True  # what the app does on ``a``, before it starts a read
    kwargs["reader"]()
    assert seen[1:] == [(None, False), (None, True)]  # the screen evaluates the query itself


def test_the_parsed_query_reaches_the_app_unless_it_was_not_applied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dataclasses

    from ticket_work import query

    made = install_app(monkeypatch, lambda app: None)
    parsed = query.parse("phase = 'working'")
    wanted = dataclasses.replace(plan(), query=parsed, query_text="phase = 'working'")
    assert screen.run(wanted) == 0
    assert made[0].kwargs["parsed"] is parsed

    reads: list[Any] = []

    def too_expensive(context: Any, parsed: Any, **kw: Any) -> Any:
        reads.append(parsed)
        if len(reads) == 1:  # the read with the query; the read without it succeeds
            raise query.QueryError("too_expensive", "x")
        return screen.source.Snapshot(ROWS, universe=ROWS)

    monkeypatch.setattr(screen.source, "read_snapshot", too_expensive)
    assert screen.run(wanted) == 0
    assert made[1].kwargs["parsed"] is None  # a query that was not applied is not kept


def test_a_costly_start_query_opens_on_the_rows_with_no_query_in_force(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dataclasses

    from ticket_work import query

    made = install_app(monkeypatch, lambda app: None)
    asked: list[Any] = []

    def read(context: Any, parsed: Any, **kw: Any) -> Any:
        asked.append(parsed)
        if parsed is not None:
            raise query.QueryError("too_expensive", "the query costs too much")
        return screen.source.Snapshot(ROWS, universe=ROWS)

    monkeypatch.setattr(screen.source, "read_snapshot", read)
    parsed = query.parse("phase = 'working'")
    wanted = dataclasses.replace(plan(), query=parsed, query_text="phase = 'working'")
    assert screen.run(wanted) == 0
    kwargs = made[0].kwargs
    assert asked == [parsed, None]  # then the universe is read without it
    assert kwargs["snapshot"].rows == ROWS and kwargs["snapshot"].universe == ROWS
    assert kwargs["parsed"] is None and kwargs["query_text"] is None  # the panel starts empty
    assert "the query was not applied" in made[0].warning
