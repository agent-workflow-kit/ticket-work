import json
import tomllib
from importlib.metadata import version

import pytest

from tests.helpers import ROOT, assert_golden, run_cli, validate_against
from ticket_work.cli import main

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

GLOBAL_FLAGS = [
    "--json",
    "--config",
    "/nonexistent.yaml",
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
def test_every_documented_form_parses(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    # A parsed command reaches the dispatcher; commands are not implemented yet, so the
    # outcome is the not_implemented error (exit 1), never a usage error (exit 2).
    assert main(["--json", *argv]) == 1
    assert _envelope(capsys.readouterr().out)["reason"] == "not_implemented"


@pytest.mark.parametrize("command", ["sync", "list", "validate", "pending", "export"])
def test_global_flags_accepted_after_the_command(
    command: str, capsys: pytest.CaptureFixture[str]
) -> None:
    flags = [
        f for i, f in enumerate(GLOBAL_FLAGS) if f != "--hook" and GLOBAL_FLAGS[i - 1] != "--hook"
    ]
    assert main([command, *flags]) == 1
    capsys.readouterr()


def test_global_flags_accepted_before_the_command(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([*GLOBAL_FLAGS, "start", "PROJ-1"]) == 1
    capsys.readouterr()


def test_flag_before_and_after_command_does_not_lose_value(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # A global flag given before the command must survive the subparser's defaults.
    assert main(["--json", "sync"]) == 1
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
    assert main(["--json", "sync"]) == 1
    out = capsys.readouterr().out
    validate_against("cli/error.json", json.loads(out))
    assert_golden("cli/not_implemented.json", out)


def test_not_implemented_without_json_names_the_command(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["show", "PROJ-1"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "not_implemented" in captured.err and "show" in captured.err


@pytest.mark.parametrize("hostile", ["--json", "\x00", "é☃", "A" * 100_000, "$(true)", "; true"])
def test_hostile_arguments_never_crash(hostile: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--json", "show", hostile]) in (1, 2)
    json.loads(capsys.readouterr().out)


def test_process_exit_codes_with_empty_path() -> None:
    ok = run_cli("--version")
    assert ok.returncode == 0 and ok.stdout.startswith("ticket-work ")
    bad = run_cli("--json", "bogus")
    assert bad.returncode == 2
    assert json.loads(bad.stdout)["error"]["code"] == "invalid_argument"
    todo = run_cli("--json", "list")
    assert todo.returncode == 1


def test_live_marker_is_registered_and_deselected_by_default() -> None:
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    options = config["tool"]["pytest"]["ini_options"]
    assert any(m.startswith("live:") for m in options["markers"])
    assert "-m 'not live'" in options["addopts"]
