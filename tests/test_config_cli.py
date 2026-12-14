"""CLI wiring of the config loader: invalid_config, human_only, --board, the actor."""

from __future__ import annotations

import json
import os
import pty
import subprocess
import sys
from pathlib import Path

import pytest

from tests.helpers import isolated_env, run_cli, validate_against
from ticket_work import actor as actor_module
from ticket_work.cli import main

GOOD = """\
boards:
  with-queue:
    site: s1
    queue_board: q
    repos:
      - {match: {}, repo: host/o/r, base: main}
  no-queue:
    site: s2
    repos:
      - {match: {}, repo: host/o/r, base: main}
"""


@pytest.fixture
def good(tmp_path: Path) -> str:
    path = tmp_path / "good.yaml"
    path.write_text(GOOD, encoding="utf-8")
    return str(path)


@pytest.fixture
def terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(actor_module, "has_terminal", lambda: True)


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict | None]:
    code = main(["--json", *argv])
    out = capsys.readouterr().out
    return code, (json.loads(out) if out.startswith("{") else None)


def reason(envelope: dict | None) -> str | None:
    assert envelope is not None
    validate_against("cli/error.json", envelope)
    return envelope["error"]["reason"]


# ---------------------------------------------------------------- invalid config


def test_invalid_config_exits_two_and_names_the_key(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("agent: {sandbox: strict}\n", encoding="utf-8")
    code, envelope = run(capsys, "--config", str(bad), "sync")
    assert code == 2
    assert reason(envelope) == "invalid_config"
    assert envelope is not None
    error = envelope["error"]
    assert error["code"] == "invalid_argument"
    assert "agent.sandbox" in error["message"]
    assert error["details"]["key"] == "agent.sandbox"


def test_invalid_config_without_json_is_text_on_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("nonsense: 1\n", encoding="utf-8")
    assert main(["--config", str(bad), "list"]) == 2
    err = capsys.readouterr().err
    assert "invalid_config" in err and "nonsense" in err


def test_missing_explicit_config_exits_two(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, envelope = run(capsys, "--config", str(tmp_path / "none.yaml"), "sync")
    assert code == 2 and reason(envelope) == "invalid_config"


def test_invalid_environment_override_exits_two_without_echoing_the_value(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("TICKET_WORK_SYNC__OVERLAP", "sekrit-value")
    code, envelope = run(capsys, "sync")
    assert code == 2 and reason(envelope) == "invalid_config"
    assert "TICKET_WORK_SYNC__OVERLAP" in json.dumps(envelope)
    assert "sekrit-value" not in json.dumps(envelope)


def test_invalid_config_in_the_user_config_directory_blocks_commands(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = tmp_path / "xdg-config" / "ticket-work" / "config.d"
    directory.mkdir(parents=True)
    (directory / "10.yaml").write_text("start: {scan_limit: 99}\n", encoding="utf-8")
    code, envelope = run(capsys, "show", "PROJ-1")
    assert code == 2 and reason(envelope) == "invalid_config"
    assert envelope is not None and "start.scan_limit" in envelope["error"]["message"]


def test_validate_is_not_blocked_by_an_invalid_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("nonsense: 1\n", encoding="utf-8")
    code, envelope = run(capsys, "--config", str(bad), "validate")
    assert code == 12 and envelope is not None
    assert envelope["error"]["details"]["problems"][0]["code"] == "invalid_config"


def test_valid_config_reaches_the_handler(good: str, capsys: pytest.CaptureFixture[str]) -> None:
    # `cron install` is the handler: the PATH of the suite has no crontab, so it fails there.
    code, envelope = run(
        capsys, "--config", good, "--actor", "human:sam", "cron", "install", "--dry-run"
    )
    assert code == 12 and reason(envelope) == "crontab_failed"


def test_version_and_help_need_no_config(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main(["--config", "/does/not/exist", "--version"])
    capsys.readouterr()


# ---------------------------------------------------------------- --board


def test_start_board_without_queue_board_is_invalid_combination(
    good: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code, envelope = run(capsys, "--config", good, "start", "--board", "no-queue")
    assert code == 2 and reason(envelope) == "invalid_combination"
    assert envelope is not None
    assert envelope["error"]["details"]["key"] == "boards.no-queue.queue_board"


def test_start_board_with_queue_board_passes(good: str, capsys: pytest.CaptureFixture[str]) -> None:
    code, envelope = run(capsys, "--config", good, "start", "--board", "with-queue")
    # the context checks pass; the start then needs ticket-queue, which the empty PATH lacks
    assert code == 12 and envelope is not None and envelope["error"]["code"] == "tool_missing"


def test_unknown_board_is_refused_for_start_and_list(
    good: str, capsys: pytest.CaptureFixture[str]
) -> None:
    for command in ("start", "list"):
        code, envelope = run(capsys, "--config", good, command, "--board", "missing")
        assert code == 2 and reason(envelope) == "invalid_combination"


def test_list_board_without_queue_board_is_allowed(
    good: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code, envelope = run(capsys, "--config", good, "list", "--board", "no-queue")
    assert code == 0 and envelope == {"items": [], "count": 0}


# ---------------------------------------------------------------- human_only


def test_yes_with_the_default_non_terminal_actor_is_human_only(
    good: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code, envelope = run(capsys, "--config", good, "start", "PROJ-1", "--yes")
    assert code == 2 and reason(envelope) == "human_only"


def test_yes_with_an_explicit_auto_actor_is_human_only_for_any_command(
    good: str, capsys: pytest.CaptureFixture[str]
) -> None:
    for command in (["sync"], ["stop", "PROJ-1"], ["confirm", "x"]):
        code, envelope = run(capsys, "--config", good, "--actor", "auto:cron", "--yes", *command)
        assert code == 2 and reason(envelope) == "human_only"


def test_yes_with_a_human_actor_passes_without_a_terminal(
    good: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code, envelope = run(
        capsys, "--config", good, "--actor", "human:sam", "--yes", "cron", "install", "--dry-run"
    )
    assert code == 12 and reason(envelope) == "crontab_failed"


@pytest.mark.parametrize(
    "command",
    [
        ["link", "PROJ-1", "host/g/p#1"],
        ["unlink", "PROJ-1", "host/g/p#1"],
        ["prune", "--item", "K-1"],
    ],
)
def test_human_only_commands_refuse_an_auto_actor(
    command: list[str], good: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code, envelope = run(capsys, "--config", good, *command)
    assert code == 2 and reason(envelope) == "human_only"
    code, envelope = run(capsys, "--config", good, "--actor", "human:sam", *command)
    # prune --item (#21), link and unlink (#35) are implemented: no state directory means no such
    # work item.
    assert code == 10 and reason(envelope) is None


def test_prune_without_item_needs_no_human(good: str, capsys: pytest.CaptureFixture[str]) -> None:
    code, envelope = run(capsys, "--config", good, "prune")
    assert code == 0 and envelope is not None and envelope["dry_run"] is False


@pytest.mark.parametrize("command", ["confirm", "reject"])
def test_confirm_and_reject_need_a_terminal_or_yes_with_a_human(
    command: str, good: str, capsys: pytest.CaptureFixture[str]
) -> None:
    base = ("--config", good, command, "pd-aaaaaaaa")
    # No terminal, default actor: human_only.
    assert run(capsys, *base)[0] == 2
    # A human actor without a terminal and without --yes: human_only.
    code, envelope = run(capsys, *base[:2], "--actor", "human:sam", *base[2:])
    assert code == 2 and reason(envelope) == "human_only"
    # A human actor with --yes passes (the dashboard route): #26 is implemented, and with no
    # state directory there is no such record.
    code, envelope = run(capsys, *base[:2], "--actor", "human:sam", "--yes", *base[2:])
    assert code == 10 and envelope is not None and envelope["error"]["code"] == "not_found"
    # An auto actor never passes, terminal or not.
    code, envelope = run(capsys, *base[:2], "--actor", "auto:cron", *base[2:])
    assert code == 2 and reason(envelope) == "human_only"


@pytest.mark.parametrize("command", ["confirm", "reject"])
def test_confirm_and_reject_pass_for_a_human_at_a_terminal(
    command: str, good: str, terminal: None, capsys: pytest.CaptureFixture[str]
) -> None:
    code, envelope = run(capsys, "--config", good, command, "pd-aaaaaaaa")
    assert code == 10 and envelope is not None and envelope["error"]["code"] == "not_found"


def test_other_commands_run_without_a_terminal_and_without_yes(
    good: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code, envelope = run(capsys, "--config", good, "cron", "install", "--dry-run")
    assert code == 12 and reason(envelope) == "crontab_failed"
    code, envelope = run(capsys, "--config", good, "start", "--auto")  # runs (#28): no jobsctl
    assert code == 12 and envelope is not None and envelope["error"]["code"] == "tool_missing"
    code, envelope = run(capsys, "--config", good, "pending")  # implemented (#26)
    assert code == 0 and envelope == {"items": [], "count": 0}
    code, envelope = run(capsys, "--config", good, "start", "K-1")  # runs: no ticketctl on PATH
    assert code == 12 and envelope is not None and envelope["error"]["code"] == "tool_missing"
    assert run(capsys, "--config", good, "list")[0] == 0


# ---------------------------------------------------------------- actor


def test_actor_default_follows_the_terminal(
    good: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from ticket_work.cli import parse_arguments
    from ticket_work.context import build_context

    path = tmp_path / "me.yaml"
    path.write_text("me: {name: sam}\n", encoding="utf-8")
    args = parse_arguments(["--config", str(path), "sync"])
    monkeypatch.setattr(actor_module, "has_terminal", lambda: False)
    assert build_context(args).actor == "auto:unknown"
    monkeypatch.setattr(actor_module, "has_terminal", lambda: True)
    assert build_context(args).actor == "human:sam"
    explicit = parse_arguments(["--config", str(path), "--actor", "auto:cron", "sync"])
    assert build_context(explicit).actor == "auto:cron"


def test_has_terminal_is_false_when_a_stream_is_not_a_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Stream:
        def __init__(self, tty: bool) -> None:
            self.tty = tty

        def isatty(self) -> bool:
            return self.tty

    for stdin, stderr in ((False, True), (True, False), (False, False)):
        monkeypatch.setattr(sys, "stdin", Stream(stdin))
        monkeypatch.setattr(sys, "stderr", Stream(stderr))
        assert actor_module.has_terminal() is False


def test_has_terminal_is_false_when_dev_tty_does_not_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Tty:
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(sys, "stdin", Tty())
    monkeypatch.setattr(sys, "stderr", Tty())

    def refuse(path: str, flags: int) -> int:
        raise OSError("no tty")

    monkeypatch.setattr(actor_module.os, "open", refuse)
    assert actor_module.has_terminal() is False


def test_subprocess_without_a_terminal_gets_the_auto_actor(tmp_path: Path) -> None:
    # --yes needs a human actor, and a child with pipes has none.
    result = run_cli("--json", "cron", "install", "--yes")
    assert result.returncode == 2
    assert json.loads(result.stdout)["error"]["reason"] == "human_only"


@pytest.mark.skipif(not hasattr(os, "setsid"), reason="needs POSIX sessions")
def test_a_real_terminal_gives_a_human_actor(tmp_path: Path) -> None:
    """A child with a pty as controlling terminal on stdin and stderr: `--yes` is accepted."""
    import fcntl
    import termios

    try:
        master, slave = pty.openpty()
    except OSError as exc:
        pytest.skip(f"no pty available: {exc}")

    def attach() -> None:
        os.setsid()
        fcntl.ioctl(slave, termios.TIOCSCTTY, 0)

    # subprocess.run kills exactly the child it started (by its own handle) when the timeout hits.
    try:
        child = subprocess.run(
            [
                sys.executable,
                "-m",
                "ticket_work",
                "--json",
                "cron",
                "install",
                "--yes",
                "--dry-run",
            ],
            stdin=slave,
            stderr=slave,
            stdout=subprocess.PIPE,
            text=True,
            env=isolated_env(tmp_path),
            cwd=tmp_path,
            preexec_fn=attach,
            timeout=60,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise  # a hang is a failure, never a skip
    except subprocess.SubprocessError as exc:
        # preexec_fn failed in the child (no controlling terminal can be set up here).
        pytest.skip(f"cannot attach a controlling terminal: {exc}")
    finally:
        os.close(master)
        os.close(slave)
    assert child.returncode == 12, child.stdout
    assert json.loads(child.stdout)["error"]["reason"] == "crontab_failed"
