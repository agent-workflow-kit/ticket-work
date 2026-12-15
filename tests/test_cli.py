import argparse
import json
import os
import subprocess
import sys
import textwrap
import tomllib
from importlib.metadata import version
from pathlib import Path

import pytest

from tests.helpers import ROOT, assert_golden, isolated_env, run_cli, validate_against
from ticket_work import cli
from ticket_work.cli import UsageError, build_parser, main, parse_arguments


@pytest.fixture(autouse=True)
def _link_commands_are_stubs(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests exercise the argument grammar and the not-implemented stub with ``link`` and
    ``unlink``; the real commands are tested in ``test_linkcmd.py``."""
    monkeypatch.setitem(cli.HANDLERS, "link", cli._not_implemented)  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setitem(cli.HANDLERS, "unlink", cli._not_implemented)  # pyright: ignore[reportPrivateUsage]


# One valid invocation per documented command form (docs/interface.md, Commands).
VALID_INVOCATIONS: list[list[str]] = [
    ["start"],
    ["start", "PROJ-1"],
    ["start", "site:PROJ-1", "--board", "b", "--skill", "s", "--mode", "headless"],
    ["start", "--auto", "--sandbox", "strict", "--dry-run"],
    ["start", "PROJ-1", "--yes"],
    ["resume", "PROJ-1"],
    ["resume", "PROJ-1", "--mode", "interactive", "--prompt-file", "-"],
    ["sync"],
    ["sync", "PROJ-1"],
    ["sync", "--early"],
    ["list"],
    ["list", "--board", "b", "--phase", "working", "--phase", "merged", "--needs-attention"],
    ["list", "--label", "a=b", "--label", "c=d", "--pr", "host/g/p#1", "--all"],
    ["show", "PROJ-1"],
    ["stop", "PROJ-1"],
    ["link", "PROJ-1", "https://example.test/o/r/pull/1"],
    ["unlink", "PROJ-1", "host/g/p#1"],
    ["pending"],
    ["pending", "--all"],
    ["confirm", "abc"],
    ["reject", "abc"],
    ["cron", "install"],
    ["cron", "install", "--sync-interval", "10m", "--with-start", "--start-interval", "30m"],
    ["cron", "uninstall"],
    ["export"],
    ["export", "--since", "2026-01-01", "--after-seq", "3", "--to", "out.jsonl"],
    ["prune"],
    ["prune", "--older-than", "30d", "--dry-run"],
    ["prune", "--item", "PROJ-1"],
    ["validate"],
    ["validate", "--probe"],
    ["_job", "site:PROJ-1"],
]

BOARD_CONFIG = """\
boards:
  b:
    site: s1
    queue_board: q
    repos:
      - {match: {}, repo: host/o/r, base: main}
"""

GLOBAL_FLAGS = [
    "--json",
    "--config",
    "cli-config.yaml",
    "--verbose",
    "--dry-run",
    "--yes",
    "--actor",
    "human:me",
    "--decision-id",
    "d1",
    "--decision-id",
    "d2",
    "--hook",
    "post-link=true",
    "--hook",
    "pre-launch=true",
]


def _global_flags(tmp_path: Path) -> list[str]:
    config = str(tmp_path / "xdg-config" / "ticket-work" / "config.yaml")
    return [config if f == "cli-config.yaml" else f for f in GLOBAL_FLAGS]


@pytest.fixture(autouse=True)
def human_terminal(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """These tests are about parsing: give them a config with board ``b`` (the private
    XDG_CONFIG_HOME of conftest) and a human at a terminal, so the config- and
    actor-dependent checks pass. Those checks are tested in test_config_cli.py."""
    directory = tmp_path / "xdg-config" / "ticket-work"
    directory.mkdir(parents=True)
    (directory / "config.yaml").write_text(BOARD_CONFIG, encoding="utf-8")
    monkeypatch.setattr("ticket_work.actor.has_terminal", lambda: True)


def _envelope(out: str) -> dict:
    return json.loads(out)["error"]


def test_version_matches_package_metadata(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == f"ticket-work {version('ticket-work')}"


def test_help_lists_every_command(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    for command in ("start", "resume", "sync", "list", "show", "stop", "link", "unlink"):
        assert command in out
    for command in ("pending", "confirm", "reject", "cron", "export", "prune", "validate"):
        assert command in out
    assert "_job" not in out  # internal command stays out of --help


@pytest.mark.parametrize("argv", VALID_INVOCATIONS, ids=lambda a: " ".join(a))
def test_every_documented_form_parses(
    argv: list[str], capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    # A parsed command reaches the dispatcher; commands are not implemented yet, so the
    # outcome is the not_implemented error (exit 1), never a usage error (exit 2).
    if argv == ["validate", "--probe"]:  # implemented (#22): see test_validate_probe
        assert parse_arguments(argv).probe is True
        return
    if argv[0] == "validate":  # implemented (#10): an explicit valid config passes, exit 0
        valid = tmp_path / "valid.yaml"
        valid.write_text(
            BOARD_CONFIG + "    status_map:\n      started: {to: Doing, from: [Todo]}\n",
            encoding="utf-8",
        )
        assert main(["--json", "--config", str(valid), *argv]) == 0
        assert json.loads(capsys.readouterr().out)["ok"] is True
        return
    if argv[0] == "start":  # implemented (#24): see test_start*
        assert parse_arguments(argv).command == "start"
        return
    if argv[0] in ("list", "show", "export", "prune"):  # implemented (#21): see test_readside*
        assert parse_arguments(argv).command == argv[0]
        return
    if argv[0] in ("pending", "confirm", "reject"):  # implemented (#26): see test_pending*
        assert parse_arguments(argv).command == argv[0]
        return
    if argv[0] == "resume":  # implemented (#31): see test_resume*
        assert parse_arguments(argv).command == "resume"
        return
    if argv[0] == "stop":  # implemented (#32): see test_stop*
        assert parse_arguments(argv).command == "stop"
        return
    if argv[0] == "sync":  # implemented (#33): see test_sync*
        assert parse_arguments(argv).command == "sync"
        return
    if argv[0] == "cron":  # implemented (#39): see test_cron
        assert parse_arguments(argv).command == "cron"
        return
    if argv[0] == "_job":  # implemented (#30): see test_job*
        assert parse_arguments(argv).command == "_job"
        return
    code = main(["--json", *argv])
    out = capsys.readouterr().out
    assert code == 1
    assert _envelope(out)["reason"] == "not_implemented"


@pytest.mark.parametrize("command", ["unlink", "validate"])
def test_global_flags_accepted_after_the_command(
    command: str, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    flags = [
        f
        for i, f in enumerate(_global_flags(tmp_path))
        if f != "--hook" and GLOBAL_FLAGS[i - 1] != "--hook"
    ]
    # validate is implemented (#10): the autouse config has no `started` rule, so it exits 12.
    expected = 12 if command == "validate" else 1
    extra = ["PROJ-1", "host/g/p#1"] if command == "unlink" else []
    assert main([command, *extra, *flags]) == expected
    capsys.readouterr()


def test_global_flags_accepted_before_the_command(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    assert main([*_global_flags(tmp_path), "unlink", "PROJ-1", "host/g/p#1"]) == 1
    capsys.readouterr()


def test_flag_before_and_after_command_does_not_lose_value(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # A global flag given before the command must survive the subparser's defaults.
    assert main(["--json", "unlink", "PROJ-1", "host/g/p#1"]) == 1
    assert capsys.readouterr().out.startswith("{")


@pytest.mark.parametrize(
    "argv",
    [
        ["bogus"],
        ["start", "--bogus"],
        ["--bogus"],
        ["start", "--mode", "weird"],
        ["resume"],
        ["show"],
        ["link", "PROJ-1"],
        ["cron"],
        ["cron", "frobnicate"],
        ["list", "--label"],
        ["--actor", "robot", "sync"],
        ["--actor", "human:", "sync"],
        ["--actor", "auto:" + "x" * 65, "sync"],
        ["--hook", "nameonly", "sync"],
        ["--hook", "post-link=true", "list"],
        ["--hook", "post-link=true", "validate"],
        ["--decision-id", "", "sync"],
        ["--decision-id", "has space", "sync"],
        ["--hook", "bogus-hook=true", "sync"],
        ["--hook", "post-link=", "sync"],
        ["start", "--auto", "PROJ-1"],
        ["--yes", "start", "--auto"],
        ["start", "--auto", "--yes"],
    ],
    ids=lambda a: " ".join(a),
)
def test_usage_errors_exit_two_with_envelope(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["--json", *argv]) == 2
    captured = capsys.readouterr()
    envelope = json.loads(captured.out)
    validate_against("cli/error.json", envelope)
    assert envelope["error"]["code"] == "invalid_argument"
    assert json.loads(captured.err) == envelope  # errors also go to stderr


def test_usage_error_without_json_is_text_on_stderr(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["bogus"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "ticket-work" in captured.err


def test_quiet_with_verbose_is_invalid_combination(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--json", "--quiet", "--verbose", "sync"]) == 2
    error = _envelope(capsys.readouterr().out)
    assert (error["code"], error["reason"]) == ("invalid_argument", "invalid_combination")


def test_no_command_is_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 2
    capsys.readouterr()


def test_not_implemented_envelope_matches_golden_and_schema(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["--json", "unlink", "PROJ-1", "host/g/p#1"]) == 1
    out = capsys.readouterr().out
    validate_against("cli/error.json", json.loads(out))
    assert_golden("cli/not_implemented.json", out)


def test_not_implemented_without_json_names_the_command(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["unlink", "PROJ-1", "host/g/p#1"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "not_implemented" in captured.err and "unlink" in captured.err


@pytest.mark.parametrize("hostile", ["\x00", "é☃", "A" * 100_000, "$(true)", "; true"])
def test_hostile_arguments_never_crash(hostile: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--json", "unlink", "PROJ-1", hostile]) == 1
    assert _envelope(capsys.readouterr().out)["reason"] == "not_implemented"


def test_dash_dash_json_is_a_positional_after_the_separator(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # `--json` after `--` is the KEY, not the flag: text mode, no JSON on stdout.
    assert main(["unlink", "PROJ-1", "--", "--json"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "not_implemented" in captured.err


def test_process_exit_codes_with_empty_path() -> None:
    ok = run_cli("--version")
    assert ok.returncode == 0 and ok.stdout.startswith("ticket-work ")
    bad = run_cli("--json", "bogus")
    assert bad.returncode == 2
    assert json.loads(bad.stdout)["error"]["code"] == "invalid_argument"
    # No crontab on the empty PATH (nothing real is reachable): a lower failure, exit 12.
    no_crontab = run_cli("--json", "cron", "install", "--dry-run")
    assert no_crontab.returncode == 12


def test_live_marker_is_registered_and_deselected_by_default() -> None:
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    options = config["tool"]["pytest"]["ini_options"]
    assert any(m.startswith("live:") for m in options["markers"])
    assert "-m 'not live'" in options["addopts"]


def _parse(*argv: str) -> argparse.Namespace:
    return parse_arguments(list(argv))


def test_repeatable_flags_before_and_after_the_command_are_merged_in_order() -> None:
    args = _parse(
        "--decision-id", "a", "--hook", "post-link=x", "sync",
        "--decision-id", "b", "--hook", "post-status=y",
    )  # fmt: skip
    assert args.decision_id == ["a", "b"]
    assert args.hook == ["post-link=x", "post-status=y"]


def test_repeatable_flags_given_once_or_never() -> None:
    assert _parse("sync").decision_id is None
    assert _parse("sync", "--decision-id", "b").decision_id == ["b"]
    assert _parse("--decision-id", "a", "sync").decision_id == ["a"]
    assert _parse("--hook", "post-link=x", "sync").hook == ["post-link=x"]


def test_scalar_flags_later_value_wins() -> None:
    assert _parse("--actor", "human:a", "sync", "--actor", "human:b").actor == "human:b"
    assert _parse("--actor", "human:a", "sync").actor == "human:a"
    assert _parse("--config", "one", "sync", "--config", "two").config == "two"


def test_global_flags_parse_to_values() -> None:
    args = _parse("--json", "--yes", "--dry-run", "--verbose", "sync")
    assert (args.json, args.yes, args.dry_run, args.verbose, args.quiet) == (
        True,
        True,
        True,
        True,
        False,
    )
    assert _parse("sync", "--quiet").quiet is True
    assert _parse("--json", "sync", "KEY").key == "KEY"


@pytest.mark.parametrize(
    "argv",
    [
        ["--actor", "--json", "sync"],
        ["--config", "--json", "sync"],
        ["--decision-id", "--json", "sync"],
        ["start", "--board", "--json"],
    ],
    ids=lambda a: " ".join(a),
)
def test_json_consumed_as_an_option_value_does_not_select_json(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(argv) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "invalid_argument" in captured.err


def test_json_flag_still_selects_json_on_usage_errors(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["sync", "--bogus", "--json"]) == 2
    assert _envelope(capsys.readouterr().out)["code"] == "invalid_argument"
    assert main(["--json=", "x"]) == 2  # not the flag: unknown option, text mode
    assert capsys.readouterr().out == ""


def test_phase_is_a_closed_set() -> None:
    schema = json.loads((ROOT / "schemas" / "defs.json").read_text(encoding="utf-8"))
    phases = schema["$defs"]["phase"]["enum"]
    for phase in phases:
        assert _parse("list", "--phase", phase).phase == [phase]
    with pytest.raises(UsageError):
        _parse("list", "--phase", "nonsense")


def test_decision_id_count_is_capped_at_the_schema_maximum(
    capsys: pytest.CaptureFixture[str],
) -> None:
    schema = json.loads((ROOT / "schemas" / "defs.json").read_text(encoding="utf-8"))
    cap = schema["$defs"]["decision_ids"]["maxItems"]
    ids = [x for i in range(cap + 1) for x in ("--decision-id", f"d{i}")]
    assert main(["--json", *ids[:-2], "unlink", "PROJ-1", "host/g/p#1"]) == 1  # exactly the cap
    capsys.readouterr()
    assert main(["--json", *ids, "sync"]) == 2
    assert _envelope(capsys.readouterr().out)["code"] == "invalid_argument"
    # split across both positions still counts the total
    assert main(["--json", *ids[:2], "sync", *ids[2:]]) == 2
    capsys.readouterr()


@pytest.mark.parametrize(
    "argv",
    [
        ["prune", "--item", "X", "--older-than", "30d"],
        ["prune", "--older-than"],
        ["sync", "--quiet", "--verbose"],
        ["export", "--after-seq", "abc"],
        ["cron", "install", "--start-interval", "7m"],
        ["cron", "install", "--sync-interval", "0m"],
        ["start", "--mode", "interactive", "--mode", "weird"],
        ["list", "--phase", "nonsense"],
    ],
    ids=lambda a: " ".join(a),
)
def test_more_usage_errors(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--json", *argv]) == 2
    validate_against("cli/error.json", json.loads(capsys.readouterr().out))


def test_quiet_after_the_command_is_accepted(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["unlink", "PROJ-1", "host/g/p#1", "--quiet"]) == 1
    capsys.readouterr()


def test_duplicate_scalar_flags_are_accepted_and_the_last_wins() -> None:
    assert _parse("start", "--board", "a", "--board", "b").board == "b"
    assert _parse("start", "--mode", "interactive", "--mode", "headless").mode == "headless"


def test_unknown_command_error_hides_the_internal_command(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["bogus"]) == 2
    err = capsys.readouterr().err
    assert "invalid choice" in err and "validate" in err
    assert "_job" not in err
    assert "_job" not in build_parser().format_help()


def test_internal_command_still_parses() -> None:
    assert _parse("_job", "w1").work_id == "w1"


def test_unwritable_stdout_keeps_the_intended_exit_code(tmp_path: Path) -> None:
    if not os.path.exists("/dev/full"):
        pytest.skip("needs /dev/full")
    cases = [
        (["--json", "cron", "install", "--dry-run"], 12),
        (["--json", "bogus"], 2),
        (["--version"], None),
    ]
    for argv, expected in cases:
        with open("/dev/full", "w", encoding="utf-8") as full:
            done = subprocess.run(
                [sys.executable, "-m", "ticket_work", *argv],
                stdout=full,
                stderr=subprocess.PIPE,
                text=True,
                env=isolated_env(tmp_path),
                cwd=tmp_path,
                timeout=60,
                check=False,
            )
        if expected is not None:
            assert done.returncode == expected, done.stderr
            assert json.loads(done.stderr)["error"]["code"] in ("lower_failed", "invalid_argument")


def test_unbuffered_unwritable_stdout_keeps_the_computed_usage_exit_code(tmp_path: Path) -> None:
    if not os.path.exists("/dev/full"):
        pytest.skip("needs /dev/full")
    with open("/dev/full", "w", encoding="utf-8") as full:
        done = subprocess.run(
            [sys.executable, "-m", "ticket_work", "--json", "bogus"],
            stdout=full,
            stderr=subprocess.PIPE,
            text=True,
            env={**isolated_env(tmp_path), "PYTHONUNBUFFERED": "1"},
            cwd=tmp_path,
            timeout=60,
            check=False,
        )
    assert done.returncode == 2, done.stderr
    assert json.loads(done.stderr)["error"]["code"] == "invalid_argument"


def test_unwritable_stderr_keeps_the_intended_exit_code(tmp_path: Path) -> None:
    if not os.path.exists("/dev/full"):
        pytest.skip("needs /dev/full")
    with open("/dev/full", "w", encoding="utf-8") as full:
        done = subprocess.run(
            [sys.executable, "-m", "ticket_work", "cron", "install", "--dry-run"],
            stdout=subprocess.PIPE,
            stderr=full,
            text=True,
            env=isolated_env(tmp_path),
            cwd=tmp_path,
            timeout=60,
            check=False,
        )
    assert done.returncode == 12


def test_usage_error_does_not_edit_echoed_user_input() -> None:
    with pytest.raises(UsageError) as info:
        parse_arguments(["a, '_job'"])
    message = str(info.value)
    assert "a, '_job'" in message
    # The choices list (whose quoting differs between Python versions) names the public
    # commands and never the internal one.
    assert "choose from" in message
    choices = message.split("choose from", 1)[1]
    assert "validate" in choices
    assert "_job" not in choices


def test_live_marked_tests_are_deselected_by_default(tmp_path: Path) -> None:
    (tmp_path / "test_sample.py").write_text(
        textwrap.dedent(
            """
            import pytest

            def test_plain():
                pass

            @pytest.mark.live
            def test_needs_network():
                raise AssertionError("must not run")
            """
        ),
        encoding="utf-8",
    )
    options = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"][
        "pytest"
    ]["ini_options"]
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\nmarkers = live: x\naddopts = {}\n".format(options["addopts"]),
        encoding="utf-8",
    )
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "--strict-markers", "-q"],
        cwd=tmp_path,
        env={**isolated_env(tmp_path), "PYTHONPATH": ""},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "1 passed" in done.stdout and "1 deselected" in done.stdout
