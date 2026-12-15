"""``browse``: the preflight order, each refusal and nothing opened before it (docs/interface.md,
browse; docs/design/browse-tui.md, Preflight order).

These tests run without Textual: a stub module stands in for the extra, and the screen itself is
replaced by a recorder (the real screen is tested in ``test_browse_pty.py`` and
``test_browse_app.py``, which need the extra).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import types
from pathlib import Path
from typing import Any

import pytest

from tests.helpers import ROOT, isolated_env
from ticket_work import actor as actor_module
from ticket_work import cli, context
from ticket_work.browse import preflight, screen
from ticket_work.statedir import StateError


class Recorder:
    """What the screen was asked to do (the stand-in for ``screen.run``)."""

    def __init__(self) -> None:
        self.plans: list[preflight.Plan] = []

    def __call__(self, plan: preflight.Plan) -> int:
        self.plans.append(plan)
        return 0


@pytest.fixture
def launched(monkeypatch: pytest.MonkeyPatch) -> Recorder:
    recorder = Recorder()
    monkeypatch.setattr(screen, "run", recorder)
    return recorder


@pytest.fixture(autouse=True)
def stub_textual(monkeypatch: pytest.MonkeyPatch) -> None:
    """The extra may or may not be installed: every test here sees a stub, so none depends on it."""
    monkeypatch.setitem(sys.modules, "textual", types.ModuleType("textual"))


@pytest.fixture
def terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """A terminal on stdin, stdout and stderr, a usable ``/dev/tty`` and TERM=xterm."""
    monkeypatch.setattr(preflight, "terminal_problem", lambda: None)
    monkeypatch.setattr(actor_module, "has_terminal", lambda: True)
    monkeypatch.setenv("TERM", "xterm")


def browse(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str]:
    """Run the CLI in process; the exit code and stderr."""
    code = cli.main(list(argv))
    return code, capsys.readouterr().err


def refusal(capsys: pytest.CaptureFixture[str], *argv: str) -> str:
    """Run ``browse``, expect exit 2, and return the ``reason`` printed in the text error line."""
    code, err = browse(capsys, *argv)
    assert code == 2, err
    line = err.strip().splitlines()[0]
    if line.startswith("{"):  # --json: the envelope
        error = json.loads(line)["error"]
        assert error["code"] == "invalid_argument"
        return error["reason"]
    assert line.startswith("ticket-work: error: invalid_argument"), line
    start = line.index("(") + 1
    return line[start : line.index(")")]


def fail_on_store(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The store must not be touched: a call is recorded (and fails)."""
    calls: list[str] = []

    def open_store_if_exists(self: context.Context) -> None:
        calls.append("store")
        raise AssertionError("the store was opened")

    monkeypatch.setattr(context.Context, "open_store_if_exists", open_store_if_exists)
    return calls


# --- tui_missing ---------------------------------------------------------------------------------

BLOCKER = textwrap.dedent(
    """
    import sys
    class Blocker:
        def find_spec(self, name, path=None, target=None):
            if name == "textual" or name.startswith("textual."):
                raise ImportError("blocked for the test")
            return None
    sys.meta_path.insert(0, Blocker())
    """
)


def child(code: str, tmp_path: Path, *, stdin: int | None = subprocess.DEVNULL) -> Any:
    """Run ``code`` in a fresh interpreter with the meta-path finder that hides Textual."""
    env = isolated_env(tmp_path)
    env["PYTHONPATH"] = str(ROOT / "src")
    return subprocess.run(
        [sys.executable, "-c", BLOCKER + textwrap.dedent(code)],
        env=env,
        cwd=tmp_path,
        stdin=stdin,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_browse_tui_missing(tmp_path: Path) -> None:
    """With a finder that raises ImportError for textual: passes with or without the extra."""
    done = child(
        "from ticket_work.cli import main; raise SystemExit(main(['--json', 'browse']))",
        tmp_path,
    )
    assert done.returncode == 2, done.stderr
    error = json.loads(done.stdout)["error"]
    assert error["code"] == "invalid_argument" and error["reason"] == "tui_missing"
    assert "ticket-work[tui]" in error["message"]
    assert "ticket-work list" in error["message"]


def test_browse_tui_missing_comes_before_every_other_check(tmp_path: Path) -> None:
    """Even with a bad flag mix and a pipe, the missing extra is what is reported."""
    done = child(
        "from ticket_work.cli import main; raise SystemExit(main(['browse', '--yes']))", tmp_path
    )
    assert done.returncode == 2
    assert "(tui_missing)" in done.stderr


def test_tui_missing_in_process(capsys: pytest.CaptureFixture[str], monkeypatch: Any) -> None:
    monkeypatch.setitem(sys.modules, "textual", None)  # an import raises ImportError
    assert refusal(capsys, "browse") == "tui_missing"


def test_every_other_command_runs_and_every_module_imports_without_textual(
    tmp_path: Path,
) -> None:
    done = child(
        """
        import importlib, pkgutil, sys
        import ticket_work
        from ticket_work.cli import main
        names = [m.name for m in pkgutil.walk_packages(ticket_work.__path__, "ticket_work.")]
        for name in names:
            if name in ("ticket_work.browse.app", "ticket_work.__main__"):
                continue  # app imports Textual; __main__ runs the command line
            importlib.import_module(name)
        assert any(n == "ticket_work.browse.preflight" for n in names), names
        code = main(["--json", "list"])
        assert not any(k == "textual" or k.startswith("textual.") for k in sys.modules)
        raise SystemExit(code)
        """,
        tmp_path,
    )
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == {"items": [], "count": 0}


# --- no_terminal ---------------------------------------------------------------------------------


class FakeStream:
    def __init__(self, tty: bool) -> None:
        self.tty = tty

    def isatty(self) -> bool:
        return self.tty

    def flush(self) -> None:
        pass

    def write(self, text: str) -> int:
        return len(text)


@pytest.fixture
def tty_path(tmp_path: Path) -> str:
    path = tmp_path / "tty"
    path.write_text("")
    return str(path)


@pytest.mark.parametrize(
    ("stdin", "stdout", "term", "problem"),
    [
        (True, True, "xterm", False),
        (False, True, "xterm", True),
        (True, False, "xterm", True),
        (True, True, "dumb", True),
        (True, True, None, True),
        (True, True, "", True),
        (True, True, "DUMB", False),  # TERM is case-sensitive, as terminfo names are
    ],
)
def test_terminal_problem_matrix(
    monkeypatch: pytest.MonkeyPatch,
    tty_path: str,
    stdin: bool,
    stdout: bool,
    term: str | None,
    problem: bool,
) -> None:
    monkeypatch.setattr(sys, "stdin", FakeStream(stdin))
    monkeypatch.setattr(sys, "stdout", FakeStream(stdout))
    monkeypatch.setattr(preflight, "TTY_PATH", tty_path)
    if term is None:
        monkeypatch.delenv("TERM", raising=False)
    else:
        monkeypatch.setenv("TERM", term)
    assert (preflight.terminal_problem() is not None) is problem


def test_terminal_problem_when_dev_tty_does_not_open(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sys, "stdin", FakeStream(True))
    monkeypatch.setattr(sys, "stdout", FakeStream(True))
    monkeypatch.setattr(preflight, "TTY_PATH", str(tmp_path / "no-such-tty"))
    monkeypatch.setenv("TERM", "xterm")
    assert preflight.terminal_problem() is not None


def test_terminal_problem_survives_a_closed_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    class Closed:
        def isatty(self) -> bool:
            raise ValueError("I/O operation on closed file")

    monkeypatch.setattr(sys, "stdin", Closed())
    assert preflight.terminal_problem() is not None


def test_browse_no_terminal_pipe(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Under pytest stdin and stdout are not terminals: exit 2 `no_terminal`, store untouched."""
    calls = fail_on_store(monkeypatch)
    monkeypatch.setenv("TERM", "xterm")
    assert refusal(capsys, "browse") == "no_terminal"
    assert calls == []
    assert not (tmp_path / "xdg-state").exists()  # nothing was created


def test_browse_no_terminal_message_names_the_cli_equivalents(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, err = browse(capsys, "browse")
    assert "ticket-work list" in err and "ticket-work show" in err


def test_browse_no_terminal_dumb(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tty_path: str
) -> None:
    """Both streams are terminals and /dev/tty opens, but TERM=dumb: refused before the store."""
    calls = fail_on_store(monkeypatch)
    monkeypatch.setattr(sys, "stdin", FakeStream(True))
    monkeypatch.setattr(sys, "stdout", FakeStream(True))
    monkeypatch.setattr(preflight, "TTY_PATH", tty_path)
    monkeypatch.setenv("TERM", "dumb")
    assert refusal(capsys, "browse") == "no_terminal"
    assert calls == []


def test_no_terminal_comes_before_invalid_combination_and_config(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("TICKET_WORK_RETENTION__WORK", "not-a-duration")
    assert refusal(capsys, "browse", "--yes", "--dry-run", "--json") == "no_terminal"


# --- the order, from invalid_combination on ------------------------------------------------------


@pytest.mark.parametrize("flag", ["--yes", "--dry-run", "--json"])
def test_browse_refuses_yes_dry_run_json(
    capsys: pytest.CaptureFixture[str], terminal: None, launched: Recorder, flag: str
) -> None:
    assert refusal(capsys, flag, "browse") == "invalid_combination"
    assert launched.plans == []


def write_config(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    return path


GOOD_CONFIG = "me: {name: tester}\n"


def test_browse_refuses_yes_dry_run_json_in_order(
    capsys: pytest.CaptureFixture[str],
    terminal: None,
    launched: Recorder,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Each check runs before the next: a later fault never hides an earlier one."""
    calls = fail_on_store(monkeypatch)
    bad_config = write_config(tmp_path, "retention: {work: nonsense}\n")
    nothing = tmp_path / "no-such-dir" / "result.json"
    everything_wrong = [
        "--config",
        str(bad_config),
        "--actor",
        "auto:x",
        "browse",
        "--focus",
        "not a key",
        "--query",
        "(((",
        "--result-file",
        str(nothing),
    ]
    # 3. invalid_combination beats the configuration, the actor, focus, query and result file
    assert refusal(capsys, "--yes", *everything_wrong) == "invalid_combination"
    # 4. the configuration beats the actor, focus, query and result file
    assert refusal(capsys, *everything_wrong) == "invalid_config"
    good = write_config(tmp_path, GOOD_CONFIG)
    everything_wrong[1] = str(good)
    # 5. the actor beats focus, query and result file
    assert refusal(capsys, *everything_wrong) == "human_only"
    del everything_wrong[2:4]
    everything_wrong.insert(2, "--actor")
    everything_wrong.insert(3, "human:me")
    # 6. focus beats query and result file
    assert refusal(capsys, *everything_wrong) == "bad_focus"
    i = everything_wrong.index("--focus")
    del everything_wrong[i : i + 2]
    # 7. the query beats the result file
    assert refusal(capsys, *everything_wrong) == "bad_query"
    i = everything_wrong.index("--query")
    del everything_wrong[i : i + 2]
    # 8. the result file beats the store
    assert refusal(capsys, *everything_wrong) == "result_file"
    assert calls == [] and launched.plans == []


def test_browse_store_is_opened_last(
    capsys: pytest.CaptureFixture[str],
    terminal: None,
    launched: Recorder,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    opened: list[str] = []
    original = context.Context.open_store_if_exists

    def spy(self: context.Context) -> Any:
        opened.append("store")
        assert launched.plans == []  # the screen comes after the store
        return original(self)

    monkeypatch.setattr(context.Context, "open_store_if_exists", spy)
    config = write_config(tmp_path, GOOD_CONFIG)
    assert cli.main(["--config", str(config), "browse"]) == 0
    assert opened == ["store"] and len(launched.plans) == 1


@pytest.mark.parametrize(
    ("reason", "exit_code", "code"),
    [("schema_newer", 12, "schema_newer"), ("unsafe_state_dir", 12, "lower_failed")],
)
def test_browse_store_failures_exit_as_list_does(
    capsys: pytest.CaptureFixture[str],
    terminal: None,
    launched: Recorder,
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
    exit_code: int,
    code: str,
) -> None:
    def broken(self: context.Context) -> None:
        raise StateError(reason, "cannot use the store")

    monkeypatch.setattr(context.Context, "open_store_if_exists", broken)
    assert cli.main(["--json", "list"]) == exit_code  # list's own exit for the same failure
    capsys.readouterr()
    assert cli.main(["browse"]) == exit_code
    assert f"error: {code}" in capsys.readouterr().err
    assert launched.plans == []


def test_browse_store_error_is_exit_1_for_state_io(
    capsys: pytest.CaptureFixture[str],
    terminal: None,
    launched: Recorder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(self: context.Context) -> None:
        raise StateError("state_io", "cannot read the store")

    monkeypatch.setattr(context.Context, "open_store_if_exists", broken)
    assert cli.main(["browse"]) == 1
    assert "internal (state_io)" in capsys.readouterr().err


# --- the actor -----------------------------------------------------------------------------------


def test_browse_auto_actor_human_only(
    capsys: pytest.CaptureFixture[str], terminal: None, launched: Recorder
) -> None:
    assert refusal(capsys, "--actor", "auto:x", "browse") == "human_only"
    assert launched.plans == []


def test_browse_no_actor_stderr_not_terminal_human_only(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    launched: Recorder,
) -> None:
    """The terminal checks pass, but the default actor needs stderr on a terminal too."""
    monkeypatch.setattr(preflight, "terminal_problem", lambda: None)
    monkeypatch.setattr(actor_module, "has_terminal", lambda: False)  # stderr redirected
    assert refusal(capsys, "browse") == "human_only"
    assert launched.plans == []


def test_browse_explicit_human_actor_stderr_redirected_passes(
    monkeypatch: pytest.MonkeyPatch, launched: Recorder
) -> None:
    monkeypatch.setattr(preflight, "terminal_problem", lambda: None)
    monkeypatch.setattr(actor_module, "has_terminal", lambda: False)
    assert cli.main(["--actor", "human:me", "browse"]) == 0
    assert launched.plans[0].actor == "human:me"


def test_browse_default_actor_is_human_me_name(
    monkeypatch: pytest.MonkeyPatch, launched: Recorder, terminal: None, tmp_path: Path
) -> None:
    config = write_config(tmp_path, "me: {name: ada}\n")
    assert cli.main(["--config", str(config), "browse"]) == 0
    assert launched.plans[0].actor == "human:ada"


@pytest.mark.parametrize(
    ("line", "seconds"),
    [
        ("", 5.0),
        ("browse: {refresh_interval: 2s}\n", 2.0),
        ("browse: {refresh_interval: 0}\n", None),
        ("browse: {refresh_interval: 0s}\n", None),
        ("browse: {refresh_interval: 1d}\n", 86400.0),
    ],
)
def test_the_refresh_interval_reaches_the_plan(
    launched: Recorder, terminal: None, tmp_path: Path, line: str, seconds: float | None
) -> None:
    config = write_config(tmp_path, "me: {name: ada}\n" + line)
    assert cli.main(["--config", str(config), "browse"]) == 0
    assert launched.plans[0].refresh_seconds == seconds


# --- --focus -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        "",
        "x",
        "--x",
        "-A-1",
        "A-1;",
        "A 1",
        "s:",
        ":A-1",
        "bad site:A-1",
        "A-1\n",
        "A-0x",
        "a" * 500,
    ],
)
def test_bad_focus_is_refused_before_the_store(
    capsys: pytest.CaptureFixture[str],
    terminal: None,
    launched: Recorder,
    monkeypatch: pytest.MonkeyPatch,
    value: str,
) -> None:
    calls = fail_on_store(monkeypatch)
    assert refusal(capsys, "browse", f"--focus={value}") == "bad_focus"
    assert calls == [] and launched.plans == []


@pytest.mark.parametrize("value", ["PROJ-123", "proj-123", "site:PROJ-123", "s:K-1"])
def test_good_focus_is_kept_for_the_screen(terminal: None, launched: Recorder, value: str) -> None:
    assert cli.main(["browse", f"--focus={value}"]) == 0
    assert launched.plans[0].focus == value


# --- --query and browse.query --------------------------------------------------------------------


def test_bad_query_is_refused_before_the_screen(
    capsys: pytest.CaptureFixture[str], terminal: None, launched: Recorder
) -> None:
    assert refusal(capsys, "browse", "--query", "phase = 'x' AND") == "bad_query"
    assert launched.plans == []


@pytest.mark.parametrize(
    ("query", "reason"),
    [
        ("nonsense = 1", "unknown_field"),
        ("phase = 'x' ORDER BY labels", "order_by_not_allowed"),
        ("phase = ", "bad_query"),
        ("x" * 1001, "bad_query"),
        ("phase = 'a\x00b'", "bad_query"),
    ],
)
def test_query_reasons_are_those_of_list(
    capsys: pytest.CaptureFixture[str],
    terminal: None,
    launched: Recorder,
    query: str,
    reason: str,
) -> None:
    assert refusal(capsys, "browse", "--query", query) == reason
    assert cli.main(["--json", "list", "--query", query]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["reason"] == reason


def test_query_error_carries_the_same_position_as_list(
    capsys: pytest.CaptureFixture[str], terminal: None, launched: Recorder, monkeypatch: Any
) -> None:
    """The error object of browse equals list's (message, reason, position)."""
    from ticket_work.browse import preflight as pf

    with pytest.raises(pf.PreflightError) as caught:
        pf.resolve_query("phase = 'x' AND", None)
    assert caught.value.reason == "bad_query"
    assert caught.value.details == {"position": 15}
    cli.main(["--json", "list", "--query", "phase = 'x' AND"])
    listed = json.loads(capsys.readouterr().out)["error"]
    assert listed["details"] == caught.value.details and listed["message"] == str(caught.value)


def test_a_good_query_is_parsed_and_kept(terminal: None, launched: Recorder) -> None:
    assert cli.main(["browse", "--query", "needs_attention ORDER BY age DESC"]) == 0
    plan = launched.plans[0]
    assert plan.query_text == "needs_attention ORDER BY age DESC" and plan.query is not None
    assert plan.warning is None


def test_the_query_flag_wins_over_the_config_key(
    terminal: None, launched: Recorder, tmp_path: Path
) -> None:
    config = write_config(tmp_path, "browse: {query: \"phase = 'working'\"}\n")
    assert cli.main(["--config", str(config), "browse", "--query", "needs_attention"]) == 0
    assert launched.plans[0].query_text == "needs_attention"


def test_the_config_key_is_used_without_the_flag(
    terminal: None, launched: Recorder, tmp_path: Path
) -> None:
    config = write_config(tmp_path, "browse: {query: \"phase = 'working'\"}\n")
    assert cli.main(["--config", str(config), "browse"]) == 0
    assert launched.plans[0].query_text == "phase = 'working'"
    assert launched.plans[0].warning is None


def test_an_invalid_config_query_warns_and_is_ignored(
    terminal: None, launched: Recorder, tmp_path: Path
) -> None:
    config = write_config(tmp_path, 'browse: {query: "phase = "}\n')
    assert cli.main(["--config", str(config), "browse"]) == 0
    plan = launched.plans[0]
    assert plan.query is None and plan.query_text is None
    assert plan.warning is not None and "browse.query" in plan.warning


def test_an_invalid_config_query_never_fails_other_commands(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    config = write_config(tmp_path, 'browse: {query: "phase = "}\n')
    assert cli.main(["--config", str(config), "--json", "list"]) == 0


def test_a_hostile_config_query_warning_is_sanitized(
    terminal: None, launched: Recorder, tmp_path: Path
) -> None:
    config = write_config(tmp_path, 'browse: {query: "phase = \\u001b[31m\\u202e"}\n')
    assert cli.main(["--config", str(config), "browse"]) == 0
    warning = launched.plans[0].warning
    assert warning is not None
    assert "\x1b" not in warning and "‮" not in warning


# --- --result-file -------------------------------------------------------------------------------


def test_result_file_path_checks(tmp_path: Path) -> None:
    folder = tmp_path / "out"
    folder.mkdir()
    (tmp_path / "target").write_text("x")
    (tmp_path / "link").symlink_to(tmp_path / "target")
    readonly = tmp_path / "ro"
    readonly.mkdir()
    readonly.chmod(0o500)
    try:
        usable = [folder / "r.json", tmp_path / "target", "relative.json"]
        unusable = [
            "",
            folder,  # a directory
            tmp_path / "link",  # a symbolic link, even to a regular file
            tmp_path / "missing" / "r.json",
            tmp_path / "target" / "r.json",  # the parent is a file
            "a\x00b",
            "bad\nname.json",
            "x" * 5000,
            folder / ("a" * 250),  # the temporary name would pass NAME_MAX
        ]
        if os.geteuid() != 0:
            unusable.append(readonly / "r.json")
        for path in usable:
            preflight.check_result_path(str(path))
        for path in unusable:
            with pytest.raises(preflight.PreflightError) as caught:
                preflight.check_result_path(str(path))
            assert caught.value.reason == "result_file"
    finally:
        readonly.chmod(0o700)
    assert sorted(p.name for p in folder.iterdir()) == []  # the check creates nothing


def test_result_file_is_kept_for_the_screen(
    terminal: None, launched: Recorder, tmp_path: Path
) -> None:
    target = tmp_path / "r.json"
    assert cli.main(["browse", "--result-file", str(target)]) == 0
    assert launched.plans[0].result_file == str(target)
    assert not target.exists()  # nothing is written by the preflight


@pytest.mark.parametrize(
    "extra", [["--focus", "A-1", "--focus", "A-2"], ["--query", "x", "--query", "y"]]
)
def test_a_repeated_flag_is_invalid_combination(
    capsys: pytest.CaptureFixture[str], terminal: None, launched: Recorder, extra: list[str]
) -> None:
    assert refusal(capsys, "browse", *extra) == "invalid_combination"


def test_a_repeated_result_file_is_invalid_combination(
    capsys: pytest.CaptureFixture[str], terminal: None, launched: Recorder
) -> None:
    assert (
        refusal(capsys, "browse", "--result-file", "a.json", "--result-file", "b.json")
        == "invalid_combination"
    )


def test_browse_takes_no_hook_flag(capsys: pytest.CaptureFixture[str]) -> None:
    code = cli.main(["browse", "--hook", "post-link=true"])
    assert code == 2 and "--hook is not accepted by browse" in capsys.readouterr().err


def test_browse_is_a_public_command_in_the_parser() -> None:
    assert "browse" in cli.PUBLIC_COMMANDS
    assert cli.build_parser().parse_args(["browse"]).command == "browse"


def test_the_plan_forwards_the_global_flags_the_children_will_need(
    terminal: None, launched: Recorder, tmp_path: Path
) -> None:
    config = write_config(tmp_path, GOOD_CONFIG)
    assert cli.main(["--config", str(config), "--verbose", "--decision-id", "d1", "browse"]) == 0
    plan = launched.plans[0]
    assert plan.config_path == str(config)
    assert plan.decision_ids == ["d1"] and plan.verbose and not plan.quiet


# --- an interrupt before the screen's own handlers ----------------------------------------------


@pytest.mark.parametrize("where", ["preflight", "screen"])
def test_an_interrupt_before_the_screen_is_130_with_no_output(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], terminal: None, where: str
) -> None:
    def interrupted(*args: Any, **kwargs: Any) -> Any:
        raise KeyboardInterrupt

    if where == "preflight":
        monkeypatch.setattr(preflight, "prepare", interrupted)
    else:
        monkeypatch.setattr(preflight, "prepare", lambda args: object())
        monkeypatch.setattr(screen, "run", interrupted)
    code = cli.main(["browse"])
    captured = capsys.readouterr()
    assert code == 130
    assert captured.err == "" and captured.out == ""
