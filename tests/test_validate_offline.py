"""`validate` without --probe: offline checks, schema and golden output."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests.helpers import assert_golden, run_cli, validate_against
from ticket_work.cli import main

BOARD = """\
boards:
  main:
    site: example
    repos:
      - {match: {}, repo: host/o/r, base: main}
    status_map:
      started: {to: Doing, from: [Todo]}
"""


def write(tmp_path: Path, text: str, name: str = "c.yaml") -> str:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return str(path)


def run(
    capsys: pytest.CaptureFixture[str], *argv: str
) -> tuple[int, dict, str]:  # code, json, stderr
    code = main(["--json", *argv])
    captured = capsys.readouterr()
    return code, json.loads(captured.out), captured.err


def warning_codes(payload: dict) -> list[str]:
    return [w["code"] for w in payload["warnings"]]


def test_valid_config_matches_schema_and_golden(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = write(tmp_path, BOARD)
    code, payload, _ = run(capsys, "--config", cfg, "validate")
    assert code == 0
    validate_against("cli/validate.json", payload)
    assert payload["ok"] is True and payload["problems"] == []
    assert_golden("cli/validate_ok.json", json.dumps(payload, indent=2) + "\n")


def test_empty_config_is_valid_and_creates_no_state(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, payload, _ = run(capsys, "validate")
    assert code == 0 and payload["boards"] == []
    validate_against("cli/validate.json", payload)
    assert not (tmp_path / "xdg-state").exists()


def test_invalid_config_fails_naming_every_key(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = write(tmp_path, "start: {scan_limit: 99}\nnonsense: 1\n")
    code, envelope, err = run(capsys, "--config", cfg, "validate")
    assert code == 12
    validate_against("cli/error.json", envelope)
    problems = envelope["error"]["details"]["problems"]
    assert {p["code"] for p in problems} == {"invalid_config"}
    text = " ".join(p["message"] for p in problems)
    assert "start.scan_limit" in text and "nonsense" in text
    assert (
        "start.scan_limit" in envelope["error"]["message"]
        or "nonsense" in envelope["error"]["message"]
    )
    assert json.loads(err) == envelope
    assert_golden("cli/validate_invalid_config.json", json.dumps(envelope, indent=2) + "\n")


def test_missing_config_file_is_a_problem(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, envelope, _ = run(capsys, "--config", str(tmp_path / "nope.yaml"), "validate")
    assert code == 12
    assert "--config" in envelope["error"]["details"]["problems"][0]["message"]


def test_site_name_over_32_characters_is_a_problem(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = write(tmp_path, BOARD.replace("example", "s" * 33))
    code, envelope, _ = run(capsys, "--config", cfg, "validate")
    assert code == 12
    assert "boards.main.site" in envelope["error"]["details"]["problems"][0]["message"]


def test_two_boards_for_one_site_is_a_problem(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    second = BOARD.split("boards:\n")[1].replace("main:", "other:", 1)
    cfg = write(tmp_path, BOARD + second)
    code, envelope, _ = run(capsys, "--config", cfg, "validate")
    assert code == 12
    assert "boards.other.site" in envelope["error"]["details"]["problems"][0]["message"]


def test_board_without_started_rule_is_a_problem(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = write(tmp_path, BOARD.split("    status_map")[0])
    code, envelope, _ = run(capsys, "--config", cfg, "validate")
    assert code == 12
    (problem,) = envelope["error"]["details"]["problems"]
    assert problem["code"] == "board_started_missing" and problem["board"] == "main"
    validate_against("cli/error.json", envelope)


def test_notices_overlap_tmux_and_setting_sources(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = write(
        tmp_path,
        BOARD
        + "jobs: {pass_env: [SSH_AUTH_SOCK, SSH_AUTH_SOCK, OTHER]}\n"
        + "agent: {env_allowlist: [SSH_AUTH_SOCK], setting_sources: [project]}\n",
    )
    code, payload, _ = run(capsys, "--config", cfg, "validate")
    assert code == 0
    validate_against("cli/validate.json", payload)
    assert warning_codes(payload) == ["pass_env_overlap", "pass_env_missing_tmux"]
    assert "SSH_AUTH_SOCK" in payload["warnings"][0]["message"]
    assert payload["ok"] is True


def test_headless_with_global_setting_sources_notice(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = write(tmp_path, BOARD + "agent: {mode: headless, setting_sources: [user]}\n")
    code, payload, _ = run(capsys, "--config", cfg, "validate")
    assert code == 0
    assert warning_codes(payload) == ["global_setting_sources_unattended"]


def test_headless_without_global_setting_sources_has_no_notice(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = write(tmp_path, BOARD + "agent: {mode: headless}\n")
    _, payload, _ = run(capsys, "--config", cfg, "validate")
    assert warning_codes(payload) == []


def test_interactive_with_tmux_listed_has_no_tmux_notice(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = write(tmp_path, BOARD + "jobs: {pass_env: [TMUX]}\n")
    _, payload, _ = run(capsys, "--config", cfg, "validate")
    assert warning_codes(payload) == []


def test_probe_is_reported_as_not_implemented(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = write(tmp_path, BOARD)
    code, payload, _ = run(capsys, "--config", cfg, "validate", "--probe")
    assert code == 0
    validate_against("cli/validate.json", payload)
    assert "probe_not_implemented" in warning_codes(payload)


def test_jobs_dir_unusable_cases(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = write(tmp_path, BOARD)
    jobs = tmp_path / "xdg-state" / "ticket-work" / "jobs"
    jobs.parent.mkdir(parents=True)
    jobs.write_text("file", encoding="utf-8")
    code, envelope, _ = run(capsys, "--config", cfg, "validate")
    assert code == 12
    assert envelope["error"]["details"]["problems"][0]["code"] == "jobs_dir_unusable"
    jobs.unlink()
    jobs.mkdir(mode=0o700)
    jobs.chmod(0o777)
    code, envelope, _ = run(capsys, "--config", cfg, "validate")
    assert code == 12
    jobs.chmod(0o700)
    code, payload, _ = run(capsys, "--config", cfg, "validate")
    assert code == 0 and payload["problems"] == []
    link = tmp_path / "link"
    link.symlink_to(jobs)
    jobs.rmdir()
    jobs.symlink_to(tmp_path)
    code, _, _ = run(capsys, "--config", cfg, "validate")
    assert code == 12


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write anywhere")
def test_jobs_dir_not_creatable(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = write(tmp_path, BOARD)
    state = tmp_path / "xdg-state" / "ticket-work"
    state.mkdir(parents=True, mode=0o700)
    state.chmod(0o500)
    try:
        code, envelope, _ = run(capsys, "--config", cfg, "validate")
    finally:
        state.chmod(0o700)
    assert code == 12
    assert envelope["error"]["details"]["problems"][0]["code"] == "jobs_dir_unusable"


def test_text_output_and_quiet_and_verbose(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = write(tmp_path, BOARD)
    assert main(["--config", cfg, "validate"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("ticket-work validate: ok") and "board main (site example)" in out
    assert main(["--config", cfg, "--quiet", "validate"]) == 0
    assert capsys.readouterr().out == ""
    assert main(["--config", cfg, "--verbose", "validate"]) == 0
    assert cfg in capsys.readouterr().out


def test_text_failure_names_key_on_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = write(tmp_path, "nonsense: 1\n")
    assert main(["--config", cfg, "validate"]) == 12
    assert "nonsense" in capsys.readouterr().err


def test_global_flags_after_command(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = write(tmp_path, BOARD)
    assert main(["validate", "--json", "--config", cfg, "--actor", "human:x"]) == 0
    validate_against("cli/validate.json", json.loads(capsys.readouterr().out))


def test_version_with_a_fresh_empty_state_dir(tmp_path: Path) -> None:
    done = run_cli("--version")
    assert done.returncode == 0 and done.stdout.startswith("ticket-work ")
    done = run_cli("--json", "validate")
    assert done.returncode == 0, done.stderr
    validate_against("cli/validate.json", json.loads(done.stdout))
