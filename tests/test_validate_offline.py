"""`validate` without --probe: offline checks, schema and golden output."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from tests.helpers import assert_golden, run_cli, validate_against
from ticket_work import __version__
from ticket_work.cli import main
from ticket_work.config import ConfigError
from ticket_work.offline_validate import MAX_MESSAGE, check_jobs_dir, config_problems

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
    problem = envelope["error"]["details"]["problems"][0]
    assert problem["code"] == "invalid_config"
    assert "--config" in problem["message"]


def test_site_name_over_32_characters_is_a_problem(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = write(tmp_path, BOARD.replace("example", "s" * 33))
    code, envelope, _ = run(capsys, "--config", cfg, "validate")
    assert code == 12
    problem = envelope["error"]["details"]["problems"][0]
    assert "boards.main.site" in problem["message"]
    assert problem["board"] == "main"


def test_two_boards_for_one_site_is_a_problem(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    second = BOARD.split("boards:\n")[1].replace("main:", "other:", 1)
    cfg = write(tmp_path, BOARD + second)
    code, envelope, _ = run(capsys, "--config", cfg, "validate")
    assert code == 12
    problem = envelope["error"]["details"]["problems"][0]
    assert "boards.other.site" in problem["message"]
    assert problem["board"] == "other"


def test_board_without_started_rule_is_a_problem(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = write(tmp_path, BOARD.split("    status_map")[0])
    code, envelope, _ = run(capsys, "--config", cfg, "validate")
    assert code == 12
    (problem,) = envelope["error"]["details"]["problems"]
    assert problem["code"] == "board_started_missing" and problem["board"] == "main"
    validate_against("cli/error.json", envelope)


def test_status_map_without_started_is_a_problem_and_names_the_board(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    second = "  zeta:\n    site: other\n    repos:\n"
    second += "      - {match: {}, repo: host/o/r, base: main}\n"
    second += "    status_map:\n      pr_opened: {to: Review}\n"
    cfg = write(tmp_path, BOARD + second)
    code, envelope, _ = run(capsys, "--config", cfg, "validate")
    assert code == 12
    (problem,) = envelope["error"]["details"]["problems"]
    assert problem["code"] == "board_started_missing" and problem["board"] == "zeta"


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


def test_headless_with_empty_global_setting_sources_has_no_notice(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = write(tmp_path, BOARD + "agent: {mode: headless, setting_sources: []}\n")
    _, payload, _ = run(capsys, "--config", cfg, "validate")
    assert warning_codes(payload) == []


def test_probe_is_reported_as_not_implemented(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = write(tmp_path, BOARD)
    code, payload, _ = run(capsys, "--config", cfg, "validate", "--probe")
    assert code == 0
    validate_against("cli/validate.json", payload)
    assert payload["probe"] is False
    (warning,) = [w for w in payload["warnings"] if w["code"] == "probe_not_implemented"]
    assert "TODO" not in warning["message"] and "#22" not in warning["message"]


def test_probe_on_invalid_config_still_fails_and_carries_the_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = write(tmp_path, "nonsense: 1\n")
    code, envelope, _ = run(capsys, "--config", cfg, "validate", "--probe")
    assert code == 12
    codes = [w["code"] for w in envelope["error"]["details"]["warnings"]]
    assert codes == ["probe_not_implemented"]


def test_problem_message_is_capped() -> None:
    problems = config_problems(ConfigError("x" * 5000))
    assert len(problems[0]["message"]) == MAX_MESSAGE


# ---- the jobs directory and the state directory ----


def state_dir(tmp_path: Path) -> Path:
    return tmp_path / "xdg-state" / "ticket-work"


def make_state(tmp_path: Path, *, mode: int = 0o700) -> Path:
    state = state_dir(tmp_path)
    state.mkdir(parents=True, mode=0o700)
    state.chmod(mode)
    return state


def problem_code_and_message(envelope: dict) -> tuple[str, str]:
    problem = envelope["error"]["details"]["problems"][0]
    return problem["code"], problem["message"]


def make_jobs_file(tmp_path: Path) -> None:
    (make_state(tmp_path) / "jobs").write_text("file", encoding="utf-8")


def make_jobs_symlink(tmp_path: Path) -> None:
    state = make_state(tmp_path)
    target = tmp_path / "real-jobs"
    target.mkdir(mode=0o700)
    (state / "jobs").symlink_to(target)


def make_jobs_mode(mode: int):  # noqa: ANN201 - a test factory
    def build(tmp_path: Path) -> None:
        jobs = make_state(tmp_path) / "jobs"
        jobs.mkdir(mode=0o700)
        jobs.chmod(mode)

    return build


def make_state_symlink(tmp_path: Path) -> None:
    real = tmp_path / "real-state"
    real.mkdir(mode=0o700)
    state_dir(tmp_path).parent.mkdir(parents=True)
    state_dir(tmp_path).symlink_to(real)


def make_state_mode(mode: int):  # noqa: ANN201 - a test factory
    def build(tmp_path: Path) -> None:
        make_state(tmp_path, mode=mode)

    return build


def make_state_file(tmp_path: Path) -> None:
    state_dir(tmp_path).parent.mkdir(parents=True)
    state_dir(tmp_path).write_text("file", encoding="utf-8")


UNUSABLE = [
    pytest.param(make_jobs_file, "jobs directory is not a plain directory", id="jobs-file"),
    pytest.param(make_jobs_symlink, "jobs directory is not a plain directory", id="jobs-symlink"),
    pytest.param(make_jobs_mode(0o777), "jobs directory is writable", id="jobs-0777"),
    pytest.param(make_jobs_mode(0o720), "jobs directory is writable", id="jobs-0720"),
    pytest.param(make_jobs_mode(0o702), "jobs directory is writable", id="jobs-0702"),
    pytest.param(make_state_symlink, "state directory is not a plain directory", id="state-link"),
    pytest.param(make_state_file, "state directory is not a plain directory", id="state-file"),
    pytest.param(make_state_mode(0o777), "state directory is writable", id="state-0777"),
    pytest.param(make_state_mode(0o770), "state directory is writable", id="state-0770"),
    pytest.param(make_state_mode(0o707), "state directory is writable", id="state-0707"),
]


@pytest.mark.parametrize(("build", "fragment"), UNUSABLE)
def test_jobs_dir_unusable_cases(
    build, fragment: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    build(tmp_path)
    cfg = write(tmp_path, BOARD)
    code, envelope, _ = run(capsys, "--config", cfg, "validate")
    assert code == 12
    kind, message = problem_code_and_message(envelope)
    assert kind == "jobs_dir_unusable" and fragment in message


@pytest.mark.parametrize("mode", [0o700, 0o750, 0o755])
def test_jobs_dir_without_group_or_other_write_passes(
    mode: int, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    make_jobs_mode(mode)(tmp_path)
    code, payload, _ = run(capsys, "--config", write(tmp_path, BOARD), "validate")
    assert code == 0 and payload["problems"] == []


@pytest.mark.parametrize("mode", [0o750, 0o755])
def test_state_dir_without_group_or_other_write_passes(
    mode: int, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    make_state(tmp_path, mode=mode)
    code, payload, _ = run(capsys, "--config", write(tmp_path, BOARD), "validate")
    assert code == 0 and payload["problems"] == []


def test_state_dir_owned_by_another_user(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = make_state(tmp_path)
    (state / "jobs").mkdir(mode=0o700)
    mine = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: mine + 1)
    found = check_jobs_dir(state)
    assert found is not None
    assert found["code"] == "jobs_dir_unusable" and "belongs to another user" in found["message"]
    assert "state directory" in found["message"]


def test_jobs_dir_owned_by_another_user(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = make_state(tmp_path)
    (state / "jobs").mkdir(mode=0o700)
    # The state directory passes (owner check patched only for the second lstat).
    mine = os.geteuid()
    real_lstat = os.lstat

    def fake_lstat(path, *args, **kwargs):  # noqa: ANN001, ANN202
        info = real_lstat(path, *args, **kwargs)
        if str(path).endswith("/jobs"):
            return os.stat_result(
                (
                    info.st_mode,
                    info.st_ino,
                    info.st_dev,
                    info.st_nlink,
                    mine + 1,
                    info.st_gid,
                    info.st_size,
                    0,
                    0,
                    0,
                )
            )
        return info

    monkeypatch.setattr(os, "lstat", fake_lstat)
    found = check_jobs_dir(state)
    assert found is not None and "jobs directory belongs to another user" in found["message"]


@pytest.mark.parametrize("mode", [0o500, 0o000])
def test_jobs_dir_not_usable_by_this_user(
    mode: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = make_state(tmp_path)
    jobs = state / "jobs"
    jobs.mkdir(mode=0o700)
    jobs.chmod(mode)
    monkeypatch.setattr(os, "access", lambda *a, **k: False)  # also holds as root
    try:
        found = check_jobs_dir(state)
    finally:
        jobs.chmod(0o700)
    assert found is not None
    assert found["code"] == "jobs_dir_unusable" and "not usable by this user" in found["message"]


def test_jobs_dir_not_creatable_when_state_dir_is_not_writable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = make_state(tmp_path)
    monkeypatch.setattr(os, "access", lambda *a, **k: False)  # also holds as root
    found = check_jobs_dir(state)
    assert found is not None and "cannot be created" in found["message"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write anywhere")
def test_jobs_dir_not_creatable_with_a_read_only_state_dir(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = make_state(tmp_path, mode=0o500)
    try:
        code, envelope, _ = run(capsys, "--config", write(tmp_path, BOARD), "validate")
    finally:
        state.chmod(0o700)
    assert code == 12
    assert problem_code_and_message(envelope)[0] == "jobs_dir_unusable"


@pytest.mark.skipif(os.geteuid() == 0, reason="root can inspect anything")
def test_state_dir_without_any_access_cannot_be_inspected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = make_state(tmp_path, mode=0o000)
    try:
        code, envelope, _ = run(capsys, "--config", write(tmp_path, BOARD), "validate")
    finally:
        state.chmod(0o700)
    assert code == 12
    assert problem_code_and_message(envelope)[0] == "jobs_dir_unusable"


def test_jobs_directory_check_runs_even_when_jobs_are_disabled(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (make_state(tmp_path) / "jobs").write_text("file", encoding="utf-8")
    cfg = write(tmp_path, BOARD + "jobs: {enabled: false}\n")
    code, envelope, _ = run(capsys, "--config", cfg, "validate")
    assert code == 12
    assert problem_code_and_message(envelope)[0] == "jobs_dir_unusable"


def test_ancestor_that_is_a_regular_file_is_a_problem(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "xdg-state").write_text("file", encoding="utf-8")
    code, envelope, _ = run(capsys, "--config", write(tmp_path, BOARD), "validate")
    assert code == 12
    assert problem_code_and_message(envelope)[0] == "jobs_dir_unusable"


def test_symlinked_ancestor_of_a_missing_state_dir_passes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    real = tmp_path / "real-state"
    real.mkdir(mode=0o700)
    link = tmp_path / "link-state"
    link.symlink_to(real)
    monkeypatch.setenv("XDG_STATE_HOME", str(link))
    code, payload, _ = run(capsys, "--config", write(tmp_path, BOARD), "validate")
    assert code == 0 and payload["problems"] == []
    assert not (real / "ticket-work").exists()


def test_symlinked_ancestor_of_an_existing_state_dir_passes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    real = tmp_path / "real-state"
    (real / "ticket-work").mkdir(parents=True, mode=0o700)
    link = tmp_path / "link-state"
    link.symlink_to(real)
    monkeypatch.setenv("XDG_STATE_HOME", str(link))
    code, payload, _ = run(capsys, "--config", write(tmp_path, BOARD), "validate")
    assert code == 0 and payload["problems"] == []


def test_dangling_symlink_ancestor_is_a_problem(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    link = tmp_path / "dangling"
    link.symlink_to(tmp_path / "nowhere")
    monkeypatch.setenv("XDG_STATE_HOME", str(link))
    code, envelope, _ = run(capsys, "--config", write(tmp_path, BOARD), "validate")
    assert code == 12
    assert problem_code_and_message(envelope)[0] == "jobs_dir_unusable"


def test_nothing_exists_up_to_the_root_is_a_problem(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        raise FileNotFoundError

    monkeypatch.setattr(os, "lstat", missing)
    monkeypatch.setattr(os, "stat", missing)
    found = check_jobs_dir(Path("/a/b/c"))
    assert found is not None and found["code"] == "jobs_dir_unusable"


def test_a_nul_byte_in_the_path_is_a_problem_not_a_crash() -> None:
    found = check_jobs_dir(Path("/tmp/a\x00b"))
    assert found is not None and found["code"] == "jobs_dir_unusable"


# ---- text output ----


def test_text_output_and_quiet_and_verbose(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = write(tmp_path, BOARD)
    assert main(["--config", cfg, "validate"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("ticket-work validate: ok") and "board main (site example)" in out
    assert "warning pass_env_missing_tmux:" in out
    assert main(["--config", cfg, "--quiet", "validate"]) == 0
    assert capsys.readouterr().out == ""
    assert main(["--config", cfg, "--verbose", "validate"]) == 0
    assert cfg in capsys.readouterr().out


def test_verbose_names_an_override_but_never_its_value(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TICKET_WORK_SYNC__OVERLAP", "4321h")
    cfg = write(tmp_path, BOARD)
    assert main(["--config", cfg, "--verbose", "validate"]) == 0
    out = capsys.readouterr().out
    assert "TICKET_WORK_SYNC__OVERLAP" in out
    assert "4321h" not in out


def test_verbose_without_files_or_overrides_says_none(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["--verbose", "validate"]) == 0
    out = capsys.readouterr().out
    assert "config files: none" in out
    assert "environment overrides: none" in out


def test_boards_are_sorted_by_name(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    body = BOARD.split("boards:\n")[1]
    zeta = body.replace("main:", "zeta:", 1).replace("example", "site-z")
    alpha = body.replace("main:", "alpha:", 1).replace("example", "site-a")
    cfg = write(tmp_path, "boards:\n" + zeta + alpha)
    code, payload, _ = run(capsys, "--config", cfg, "validate")
    assert code == 0
    assert [b["name"] for b in payload["boards"]] == ["alpha", "zeta"]


def test_verbose_output_has_no_escape_sequence_from_a_file_name(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = write(tmp_path, BOARD, name="c\x1b[31mred.yaml")
    assert main(["--config", cfg, "--verbose", "validate"]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out and "config files:" in out


def test_text_failure_prints_every_problem_on_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = write(tmp_path, "start: {scan_limit: 99}\nnonsense: 1\n")
    assert main(["--config", cfg, "validate"]) == 12
    captured = capsys.readouterr()
    assert captured.out == ""
    lines = captured.err.splitlines()
    assert lines[0].startswith("ticket-work: error: lower_failed")
    assert "validate found 2 problem(s)" in lines[0]
    assert any("nonsense" in line for line in lines[1:])
    assert any("start.scan_limit" in line for line in lines[1:])
    assert len(lines) == 3


def test_text_failure_lines_are_sanitized(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = write(tmp_path, "bad\x1b[31mkey: 1\n")
    assert main(["--config", cfg, "validate"]) == 12
    assert "\x1b" not in capsys.readouterr().err


def test_quiet_failure_still_exits_12_with_the_error_on_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = write(tmp_path, "nonsense: 1\n")
    assert main(["--config", cfg, "--quiet", "validate"]) == 12
    captured = capsys.readouterr()
    assert captured.out == "" and "nonsense" in captured.err


def test_global_flags_after_command(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = write(tmp_path, BOARD)
    assert main(["validate", "--json", "--config", cfg, "--actor", "human:x"]) == 0
    payload = json.loads(capsys.readouterr().out)
    validate_against("cli/validate.json", payload)
    assert [b["name"] for b in payload["boards"]] == ["main"]


def test_trailing_config_of_an_invalid_file_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = write(tmp_path, "nonsense: 1\n")
    assert main(["validate", "--json", "--config", cfg]) == 12
    assert json.loads(capsys.readouterr().out)["error"]["details"]["problems"]


# ---- no side effects ----


def snapshot(root: Path) -> set[tuple[str, int]]:
    return {(str(p.relative_to(root)), p.lstat().st_mode) for p in root.rglob("*")}


def test_validate_creates_no_file_and_starts_no_process(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def forbidden(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        raise AssertionError("validate must not start a process")

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    for name in ("execv", "execve", "execvp", "execvpe", "system", "posix_spawn"):
        if hasattr(os, name):
            monkeypatch.setattr(os, name, forbidden)
    cfg = write(tmp_path, BOARD)
    make_state(tmp_path)
    before = snapshot(tmp_path)
    code, _, _ = run(capsys, "--config", cfg, "validate", "--probe")
    assert code == 0
    assert snapshot(tmp_path) == before
    assert not (state_dir(tmp_path) / "jobs").exists()


def test_version_output_is_exact() -> None:
    done = run_cli("--version")
    assert done.returncode == 0
    assert done.stdout == f"ticket-work {__version__}\n"


def test_version_with_a_fresh_empty_state_dir(tmp_path: Path) -> None:
    done = run_cli("--json", "validate")
    assert done.returncode == 0, done.stderr
    validate_against("cli/validate.json", json.loads(done.stdout))
