"""`validate --probe`: tools, sites, boards, hosts and ticket-queue against the fake siblings."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from tests.fakes import FakeTools
from tests.helpers import assert_golden, isolated_env, validate_against
from ticket_work import bundle, gateway, probe_checks
from ticket_work.cli import main
from ticket_work.config import load_config
from ticket_work.gateway import Gateway, GatewayError, LowerFailure, command_of
from ticket_work.offline_validate import validate_offline
from ticket_work.probe_checks import MINIMUM_VERSIONS, parse_version

BOARD = """\
boards:
  main:
    site: alpha
    repos:
      - {match: {}, repo: host.example/org/repo, base: main}
    status_map:
      started: {to: Doing, from: [Todo]}
"""
READ_ONLY = {
    ("ticketctl", ("whoami",)),
    ("ticketctl", ("sites", "resolve")),
    ("ticketctl", ("sprints", "resolve")),
    ("wtctl", ("locate",)),
    ("forgectl", ("whoami",)),
    ("ticket-queue", ("validate",)),
}


def write(tmp_path: Path, text: str, name: str = "c.yaml") -> str:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return str(path)


def run(capsys: pytest.CaptureFixture[str], cfg: str, *extra: str) -> tuple[int, dict[str, Any]]:
    code = main(["--json", "--config", cfg, "validate", "--probe", *extra])
    captured = capsys.readouterr()
    return code, json.loads(captured.out or captured.err)


def details(envelope: dict[str, Any]) -> dict[str, Any]:
    validate_against("cli/error.json", envelope)
    return envelope["error"]["details"]


def codes(items: list[dict[str, Any]]) -> list[str]:
    return [i["code"] for i in items]


def script(tmp_path: Path, name: str, body: str) -> str:
    path = tmp_path / name
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return str(path)


def version_only(tmp_path: Path, name: str, version_body: str) -> str:
    """A tool whose ``--version`` runs ``version_body`` and whose other calls exit 1."""
    return script(tmp_path, name, f'case "$1" in --version) {version_body};; *) exit 1;; esac')


# --- pass ------------------------------------------------------------------------------------


def test_probe_passes_against_the_fakes(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    code, payload = run(capsys, write(tmp_path, BOARD))
    assert code == 0, payload
    validate_against("cli/validate.json", payload)
    assert payload["ok"] is True and payload["probe"] is True
    assert [t["name"] for t in payload["tools"]] == list(gateway.TOOLS)
    assert all(t["found"] and t["version"] for t in payload["tools"])
    assert payload["boards"] == [
        {"name": "main", "site": "alpha", "repos_resolved": 1, "sprint_board": None}
    ]
    assert payload["problems"] == []
    assert_golden("cli/validate_probe_ok.json", json.dumps(payload, indent=2) + "\n")


def test_probe_makes_only_the_documented_read_only_calls(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    run(capsys, write(tmp_path, BOARD))
    calls = fakes.calls()
    assert calls
    assert {(c.tool, c.command) for c in calls} <= READ_ONLY
    queue = next(c for c in calls if c.tool == "ticket-queue")
    assert "--probe" not in queue.argv  # its own probe can cost money


def test_without_probe_no_sibling_is_called(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    code = main(["--json", "--config", write(tmp_path, BOARD), "validate"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 0 and payload["probe"] is False and payload["tools"] == []
    assert payload["boards"][0]["repos_resolved"] == 0
    assert fakes.calls() == []


def test_probe_on_invalid_config_runs_nothing(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    code, envelope = run(capsys, write(tmp_path, "nonsense: 1\n"))
    assert code == 12 and codes(details(envelope)["problems"]) == ["invalid_config"]
    assert fakes.calls() == []


# --- tools -----------------------------------------------------------------------------------


def test_missing_tool_is_a_problem_naming_the_install_command(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = write(tmp_path, BOARD + f"tools: {{wtctl: {tmp_path / 'nope'}}}\n")
    code, envelope = run(capsys, cfg)
    assert code == 12
    info = details(envelope)
    (problem,) = info["problems"]
    assert problem["code"] == "tool_missing" and problem["tool"] == "wtctl"
    assert gateway.INSTALL_COMMANDS["wtctl"] in problem["message"]
    assert_golden("cli/validate_probe_tool_missing.json", json.dumps(envelope, indent=2) + "\n")
    # The tool is gone, so its dependent checks were skipped, not failed.
    assert not [c for c in fakes.calls() if c.tool == "wtctl"]


def test_optional_jobsctl_missing_is_no_problem_when_jobs_are_off(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    extra = f"jobs: {{enabled: false}}\ntools: {{jobsctl: {tmp_path / 'nope'}}}\n"
    code, payload = run(capsys, write(tmp_path, BOARD + extra))
    assert code == 0
    assert {"name": "jobsctl", "found": False, "version": None, "minimum": None} in payload["tools"]
    on = write(tmp_path, BOARD + f"tools: {{jobsctl: {tmp_path / 'nope'}}}\n", "on.yaml")
    code, envelope = run(capsys, on)
    assert code == 12 and details(envelope)["problems"][0]["tool"] == "jobsctl"


def test_tool_too_old_is_a_problem(
    tmp_path: Path,
    fakes: FakeTools,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(MINIMUM_VERSIONS, "forgectl", "9.0.0")
    code, envelope = run(capsys, write(tmp_path, BOARD))
    assert code == 12
    (problem,) = details(envelope)["problems"]
    assert problem["code"] == "tool_too_old" and problem["tool"] == "forgectl"
    assert (
        "9.0.0" in problem["message"] and gateway.INSTALL_COMMANDS["forgectl"] in problem["message"]
    )
    assert_golden("cli/validate_probe_tool_too_old.json", json.dumps(envelope, indent=2) + "\n")


def test_tool_at_its_minimum_passes(
    tmp_path: Path,
    fakes: FakeTools,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(MINIMUM_VERSIONS, "wtctl", "1.2.2")
    code, payload = run(capsys, write(tmp_path, BOARD))
    assert code == 0
    assert {"name": "wtctl", "found": True, "version": "1.2.2", "minimum": "1.2.2"} in payload[
        "tools"
    ]


@pytest.mark.parametrize(
    "body",
    [
        "echo banana",
        "printf '\\033[31mforgectl 0.1.0\\n'",
        "exit 3",
        "head -c 100000 /dev/zero | tr '\\0' 9",
        "printf ''",
    ],
)
def test_unreadable_version_warns_and_never_echoes_the_output(
    body: str, tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    monkey = script(tmp_path, "forgectl", body)
    cfg = write(tmp_path, BOARD + f"tools: {{forgectl: {monkey}}}\n")
    code, payload = run(capsys, cfg)
    assert code == 0
    assert "tool_version_unknown" in [w["code"] for w in payload["warnings"]]
    forge = next(t for t in payload["tools"] if t["name"] == "forgectl")
    assert forge["found"] is True and forge["version"] is None
    text = json.dumps(payload)
    assert "banana" not in text and "\\u001b" not in text and "99999" not in text
    validate_against("cli/validate.json", payload)


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("ticketctl 0.42.2\n", (0, 42, 2)),
        ("0.52.0", (0, 52, 0)),
        ("forgectl v1.2.3-rc1", (1, 2, 3)),
        ("", None),
        ("forgectl", None),
        ("forgectl 1.2", None),
        ("forgectl 1.2.3 extra words", None),
        ("forgectl 1.2.3\nsecond line", (1, 2, 3)),
        ("x " * 100 + "1.2.3", None),
        ("forgectl 99999999.1.1", None),
        ("\x1b[1m1.2.3", None),
    ],
)
def test_parse_version(text: str, want: tuple[int, int, int] | None) -> None:
    assert parse_version(text) == want


# --- sites -----------------------------------------------------------------------------------


def test_site_that_ticketctl_cannot_use_is_a_problem(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes.fail_error("ticketctl", 12, "auth_required", "no <b>token</b>", command="whoami")
    code, envelope = run(capsys, write(tmp_path, BOARD))
    assert code == 12
    (problem,) = details(envelope)["problems"]
    assert problem["code"] == "site_unusable" and problem["board"] == "main"
    assert problem["tool"] == "ticketctl" and "auth_required" in problem["message"]
    assert "<b>" not in problem["message"]  # the lower message is never echoed
    assert_golden("cli/validate_probe_site_unusable.json", json.dumps(envelope, indent=2) + "\n")


@pytest.mark.parametrize("payload", [{"unexpected": 1}, [], "text", {"account_id": 5}])
def test_site_answer_without_an_account_is_a_problem(
    payload: Any, tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes.respond("ticketctl", "whoami", payload=payload, validate=False)
    code, envelope = run(capsys, write(tmp_path, BOARD))
    assert code == 12 and codes(details(envelope)["problems"]) == ["site_unusable"]


def test_site_answer_that_is_not_json_is_a_problem(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes.fail_exit("ticketctl", 0, "whoami", stdout="not json")
    code, envelope = run(capsys, write(tmp_path, BOARD))
    assert code == 12 and codes(details(envelope)["problems"]) == ["site_unusable"]


PROJECT_BOARD = BOARD.replace("match: {}", "match: {project: PROJ}")


def test_project_that_resolves_to_the_boards_site_is_quiet(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    code, payload = run(capsys, write(tmp_path, PROJECT_BOARD))
    assert code == 0 and payload["warnings"] == [
        w for w in payload["warnings"] if w["code"] == "pass_env_missing_tmux"
    ]
    resolve = [c for c in fakes.calls("ticketctl") if c.command == ("sites", "resolve")]
    assert [c.argv for c in resolve] == [("sites", "resolve", "--project", "PROJ", "--json")]


def test_project_that_resolves_elsewhere_warns(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes.respond(
        "ticketctl", "sites resolve", payload={"key": None, "site": "beta", "rule": "project"}
    )
    code, payload = run(capsys, write(tmp_path, PROJECT_BOARD))
    assert code == 0
    (warning,) = [w for w in payload["warnings"] if w["code"] == "site_resolution_differs"]
    assert warning["board"] == "main" and "beta" in warning["message"]
    assert_golden("cli/validate_probe_warnings.json", json.dumps(payload, indent=2) + "\n")


def test_site_resolution_failure_warns_without_echoing(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes.fail_exit("ticketctl", 21, "sites resolve", stdout="{}", stderr="secret detail")
    code, payload = run(capsys, write(tmp_path, PROJECT_BOARD))
    assert code == 0
    assert "site_resolve_failed" in codes(payload["warnings"])
    assert "secret detail" not in json.dumps(payload)


def test_project_names_that_are_not_keys_are_not_sent(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = write(tmp_path, BOARD.replace("match: {}", "match: {project: '-x --site y'}"))
    code, _ = run(capsys, cfg)
    assert code == 0
    assert not [c for c in fakes.calls() if c.command == ("sites", "resolve")]


@pytest.mark.parametrize("project", ["PROJ", "A_b9"])
def test_site_resolution_names_the_project_not_a_made_up_key(
    project: str, tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    run(capsys, write(tmp_path, BOARD.replace("match: {}", f"match: {{project: {project}}}")))
    (call,) = [c for c in fakes.calls("ticketctl") if c.command == ("sites", "resolve")]
    assert call.argv[:3] == ("sites", "resolve", "--project") and call.argv[3] == project
    assert not any(a.endswith("-1") for a in call.argv)


def test_several_sprint_boards_notice(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = write(
        tmp_path,
        BOARD.replace("{to: Doing, from: [Todo]}", "{to: Doing, from: [Todo], sprint: open}"),
    )
    fakes.fail_error(
        "ticketctl", 21, "ambiguous_board", "two boards", command="sprints resolve", validate=False
    )
    code, payload = run(capsys, cfg)
    assert code == 0
    (warning,) = [w for w in payload["warnings"] if w["code"] == "sprint_board_missing"]
    assert warning["board"] == "main" and "sprint_board" in warning["message"]


def test_sprint_board_set_or_no_sprint_rule_makes_no_call(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    with_board = BOARD.replace("    repos:", "    sprint_board: Main\n    repos:").replace(
        "{to: Doing, from: [Todo]}", "{to: Doing, from: [Todo], sprint: open}"
    )
    run(capsys, write(tmp_path, with_board))
    run(capsys, write(tmp_path, BOARD, "plain.yaml"))
    assert not [c for c in fakes.calls() if c.command == ("sprints", "resolve")]


# --- boards and repositories -----------------------------------------------------------------

TWO_REPOS = BOARD.replace(
    "    repos:\n",
    "    repos:\n      - {match: {label: a}, repo: host.example/org/other, base: main}\n",
)


def test_unresolved_repository_is_a_problem_and_counts(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes.fail_error(
        "wtctl", 12, "clone_failed", "boom", command="locate", argv_has=("host.example/org/other",)
    )
    code, envelope = run(capsys, write(tmp_path, TWO_REPOS))
    assert code == 12
    (problem,) = details(envelope)["problems"]
    assert problem["code"] == "repo_unresolved" and problem["board"] == "main"
    assert "host.example/org/other" in problem["message"] and "boom" not in problem["message"]
    assert_golden("cli/validate_probe_repo_unresolved.json", json.dumps(envelope, indent=2) + "\n")


def test_repositories_are_counted_and_deduplicated(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    twice = BOARD.replace(
        "    repos:\n",
        "    repos:\n      - {match: {label: a}, repo: host.example/org/repo, base: dev}\n",
    )
    code, payload = run(capsys, write(tmp_path, twice))
    assert code == 0 and payload["boards"][0]["repos_resolved"] == 1
    assert len([c for c in fakes.calls("wtctl")]) == 1
    code, payload = run(capsys, write(tmp_path, TWO_REPOS, "two.yaml"))
    assert payload["boards"][0]["repos_resolved"] == 2


def test_locate_that_names_no_clone_is_a_problem(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes.respond("wtctl", "locate", payload={"odd": 1}, validate=False)
    code, envelope = run(capsys, write(tmp_path, BOARD))
    assert code == 12 and codes(details(envelope)["problems"]) == ["repo_unresolved"]


def test_locate_that_cannot_answer_is_a_warning_not_a_problem(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes.fail_exit("wtctl", 1, "locate", stdout="", stderr="x")
    code, payload = run(capsys, write(tmp_path, BOARD))
    assert code == 0
    (warning,) = [w for w in payload["warnings"] if w["code"] == "repo_check_failed"]
    assert warning["tool"] == "wtctl"
    assert payload["boards"][0]["repos_resolved"] == 0


# --- hosts and ticket-queue ------------------------------------------------------------------


def test_host_without_a_login_warns(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes.respond("forgectl", "whoami", payload={"errors": [], "hosts": []}, validate=False)
    code, payload = run(capsys, write(tmp_path, BOARD))
    assert code == 0
    (warning,) = [w for w in payload["warnings"] if w["code"] == "host_login_unresolved"]
    assert "host.example" in warning["message"] and warning["tool"] == "forgectl"
    whoami = [c for c in fakes.calls("forgectl")]
    assert [c.argv for c in whoami][0][:2] == ("whoami", "--host=host.example")


def test_forgectl_failure_warns(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes.fail_error("forgectl", 12, "auth_required", "no", command="whoami")
    code, payload = run(capsys, write(tmp_path, BOARD))
    assert code == 0 and "host_login_unresolved" in codes(payload["warnings"])


def test_ticket_queue_problems_are_warnings(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes.respond("ticket-queue", "validate", sample="validate/failed", code=12)
    code, payload = run(capsys, write(tmp_path, BOARD))
    assert code == 0 and payload["ok"] is True
    (warning,) = [w for w in payload["warnings"] if w["code"] == "ticket_queue_check_failed"]
    assert warning["tool"] == "ticket-queue" and "claude-session" in warning["message"]


def test_ticket_queue_messages_are_sanitized_and_bounded(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    checks = [{"name": f"c{i}", "ok": False, "message": "\x1b[2J" + "x" * 5000} for i in range(40)]
    fakes.respond(
        "ticket-queue", "validate", payload={"ok": False, "checks": checks}, validate=False, code=12
    )
    code, payload = run(capsys, write(tmp_path, BOARD))
    assert code == 0
    queue = [w for w in payload["warnings"] if w["code"] == "ticket_queue_check_failed"]
    assert len(queue) == probe_checks.MAX_QUEUE_CHECKS
    assert all(len(w["message"]) <= 1024 and "\x1b" not in w["message"] for w in queue)
    assert "<U+001B>" in queue[0]["message"]
    validate_against("cli/validate.json", payload)


@pytest.mark.parametrize(
    "stdout", ["", "[]", '{"checks": 5}', '{"ok": false}', '{"ok": false, "checks": [1, null]}']
)
def test_odd_ticket_queue_shapes_never_crash(
    stdout: str, tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes.fail_exit("ticket-queue", 12, "validate", stdout=stdout)
    code, payload = run(capsys, write(tmp_path, BOARD))
    assert code == 0 and payload["ok"] is True
    validate_against("cli/validate.json", payload)
    if stdout.startswith("{"):  # exit 12 without a named failed check is still a warning
        assert "ticket_queue_check_failed" in codes(payload["warnings"])
    else:
        assert "ticket_queue_validate_failed" in codes(payload["warnings"])


def test_ticket_queue_crash_exit_warns(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes.fail_exit("ticket-queue", 1, "validate", stdout="{}")
    code, payload = run(capsys, write(tmp_path, BOARD))
    assert code == 0 and "ticket_queue_validate_failed" in codes(payload["warnings"])


def test_an_unknown_command_in_a_fake_does_not_crash_validate(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    # A sibling that answers every call with a usage error (exit 2) yields notes and problems.
    for tool in gateway.TOOLS:
        fakes.fail_exit(tool, 2, None, stdout="", stderr="usage")
    code, envelope = run(capsys, write(tmp_path, BOARD))
    assert code == 12
    assert {p["code"] for p in details(envelope)["problems"]} <= {"site_unusable"}


# --- offline config checks (no subprocess) ---------------------------------------------------


def test_unusable_bundled_plugin_is_a_problem(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(plugin: Path | None = None) -> str:
        raise bundle.BundleError("marker_invalid")

    monkeypatch.setattr(bundle, "read_marker", broken)
    code = main(["--json", "--config", write(tmp_path, BOARD), "validate"])
    problems = details(json.loads(capsys.readouterr().err))["problems"]
    assert code == 12 and codes(problems) == ["plugin_unusable"]
    assert "marker_invalid" in problems[0]["message"]


def test_missing_plugin_dir_is_a_problem_not_a_crash(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def gone() -> Path:
        raise bundle.BundleError("plugin_missing")

    monkeypatch.setattr(bundle, "plugin_dir", gone)
    code = main(["--json", "--config", write(tmp_path, BOARD), "validate"])
    problems = details(json.loads(capsys.readouterr().err))["problems"]
    assert code == 12 and codes(problems) == ["plugin_unusable"]


def test_custom_profile_must_be_a_readable_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = write(tmp_path, BOARD + f"agent: {{permission_profile: {tmp_path / 'none.json'}}}\n")
    code = main(["--json", "--config", cfg, "validate"])
    problems = details(json.loads(capsys.readouterr().err))["problems"]
    assert code == 12 and codes(problems) == ["profile_unusable"]
    good = tmp_path / "p.json"
    good.write_text("{}", encoding="utf-8")
    cfg = write(tmp_path, BOARD + f"agent: {{permission_profile: {good}}}\n", "ok.yaml")
    assert main(["--json", "--config", cfg, "validate"]) == 0
    capsys.readouterr()
    os.chmod(good, stat.S_IWUSR)
    cfg_dir = write(tmp_path, BOARD + f"agent: {{permission_profile: {tmp_path}}}\n", "dir.yaml")
    assert main(["--json", "--config", cfg_dir, "validate"]) == 12


def test_other_skill_warns(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = write(tmp_path, BOARD + "agent: {skill: other:skill}\n")
    code = main(["--json", "--config", cfg, "validate"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    (warning,) = [w for w in payload["warnings"] if w["code"] == "skill_name_mismatch"]
    assert "other:skill" in warning["message"]


def test_bundled_skill_name_does_not_warn(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    main(["--json", "--config", write(tmp_path, BOARD), "validate"])
    payload = json.loads(capsys.readouterr().out)
    assert "skill_name_mismatch" not in codes(payload["warnings"])


# --- gateway additions -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        ["--version", "transition", "K-1"],
        ["--version", "--", "create"],
        ["--version", "--site", "x"],
        ["--version", "--version"],
        ["--version", "--json"],
    ],
)
def test_only_a_bare_version_flag_is_a_read(args: list[str]) -> None:
    assert gateway.is_write("ticketctl", args) is True


def test_version_flag_is_not_a_write() -> None:
    assert gateway.is_write("ticketctl", ["--version"]) is False
    assert gateway.is_write("wtctl", ["locate", "x", "--json"]) is True


def test_unaudited_locate_is_only_for_locate(fakes: FakeTools) -> None:
    gw = Gateway()
    with pytest.raises(GatewayError):
        gw.call("wtctl", ["create", "x"], unaudited_locate=True)
    with pytest.raises(GatewayError):
        gw.call("ticketctl", ["transition", "K-1"], unaudited_locate=True)
    with pytest.raises(GatewayError):
        gw.call("wtctl", ["locate", "x", "--json"])  # still needs an attempt by default
    assert gw.call("wtctl", ["locate", "x", "--json"], unaudited_locate=True).exit_code == 0


# --- round 1 hardening -----------------------------------------------------------------------

TWO_BOARDS = BOARD + (
    "  second:\n    site: beta\n    repos:\n"
    "      - {match: {}, repo: host.example/org/repo2, base: main}\n"
    "    status_map:\n      started: {to: Doing, from: [Todo]}\n"
)
SPRINT_BOARD = BOARD.replace("{to: Doing, from: [Todo]}", "{to: Doing, from: [Todo], sprint: open}")


def fake_gateway(fakes: FakeTools, **kwargs: Any) -> Gateway:
    return Gateway(env={**isolated_env(fakes.bin.parent), "PATH": str(fakes.bin)}, **kwargs)


def probe_with(tmp_path: Path, text: str, gw: Gateway) -> dict[str, Any]:
    config = load_config(write(tmp_path, text, "direct.yaml"))
    payload = validate_offline(config, None, probe=True, gateway=gw).payload
    validate_against("cli/validate.json", payload)
    return payload


class FailingGateway(Gateway):
    """Fails one command with the failure the real gateway raises; everything else is real."""

    def __init__(
        self, fakes: FakeTools, tool: str, command: tuple[str, ...], cause: str, **kw: Any
    ) -> None:
        super().__init__(env={**isolated_env(fakes.bin.parent), "PATH": str(fakes.bin)}, **kw)
        self.failing = (tool, command, cause)

    def call(self, tool: str, args: Any, **kwargs: Any) -> Any:
        failing_tool, command, cause = self.failing
        if tool == failing_tool and command_of(tool, list(args)) == command:
            raise LowerFailure(
                code="lower_failed",
                message=f"{tool} failed",
                tool=tool,
                details={"cause": cause},
                transient=True,
            )
        return super().call(tool, args, **kwargs)


# 1: a config value never reaches a sibling as an option


@pytest.mark.parametrize("repo", ["-x", "--json", "-"])
def test_repo_ids_that_look_like_options_are_never_sent(
    repo: str, tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = write(tmp_path, BOARD.replace("host.example/org/repo", repo))
    code, payload = run(capsys, cfg)
    assert code == 0
    assert not fakes.calls("wtctl") or all(c.command != ("locate",) for c in fakes.calls("wtctl"))
    assert not [a for c in fakes.calls() for a in c.argv if a == repo and c.tool == "wtctl"]
    assert "repo_check_failed" in codes(payload["warnings"])
    assert payload["boards"][0]["repos_resolved"] == 0
    assert fakes.violations() == []


# 2: ticket-queue checks


def test_a_check_without_a_true_ok_is_failed(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    checks = [
        {"name": "missing"},
        {"name": "text", "ok": "yes"},
        {"name": "num", "ok": 1},
        {"name": "fine", "ok": True},
    ]
    fakes.respond(
        "ticket-queue", "validate", payload={"ok": True, "checks": checks}, validate=False
    )
    code, payload = run(capsys, write(tmp_path, BOARD))
    assert code == 0
    texts = [w["message"] for w in payload["warnings"] if w["code"] == "ticket_queue_check_failed"]
    assert len(texts) == 3 and not any("fine" in t for t in texts)


@pytest.mark.parametrize("body", ['{"error": {"code": "x"}}', '{"ok": 0, "checks": []}', "{}"])
def test_exit_12_without_a_named_failed_check_is_a_warning(
    body: str, tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes.fail_exit("ticket-queue", 12, "validate", stdout=body)
    code, payload = run(capsys, write(tmp_path, BOARD))
    assert code == 0 and "ticket_queue_check_failed" in codes(payload["warnings"])


# 3: an unreadable version always warns


@pytest.mark.parametrize("tool", ["wtctl", "ticket-queue", "jobsctl"])
@pytest.mark.parametrize("body", ["echo banana", "exit 3"])
def test_unreadable_version_of_a_tool_without_a_minimum_warns(
    tool: str, body: str, tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    assert MINIMUM_VERSIONS[tool] is None
    cfg = write(tmp_path, BOARD + f"tools: {{{tool}: {version_only(tmp_path, tool, body)}}}\n")
    main(["--json", "--config", cfg, "validate", "--probe"])
    captured = capsys.readouterr()
    payload = json.loads(captured.out or captured.err)
    payload = payload if "warnings" in payload else payload["error"]["details"]
    warning = next(w for w in payload["warnings"] if w["code"] == "tool_version_unknown")
    assert warning["tool"] == tool and "minimum" in warning["message"]


@pytest.mark.parametrize("cause", ["timeout", "output_too_large", "spawn_failed"])
def test_a_version_call_that_fails_warns_for_every_tool(
    cause: str, tmp_path: Path, fakes: FakeTools
) -> None:
    gw = FailingGateway(fakes, "wtctl", (), cause)
    payload = probe_with(tmp_path, BOARD, gw)
    (warning,) = [w for w in payload["warnings"] if w["code"] == "tool_version_unknown"]
    assert warning["tool"] == "wtctl" and cause in warning["message"]
    assert payload["ok"] is True


# 4: a failing tool is not called again


class ShortWhoamiGateway(Gateway):
    """Only the call that is meant to hang gets the short timeout (2 s: the hanging fake logs its
    start only after interpreter start-up, which can be slow on a loaded machine); every healthy
    call (each is a fresh interpreter) keeps a generous one."""

    def call(self, tool: str, args: Any, **kwargs: Any) -> Any:
        if tool == "ticketctl" and command_of(tool, list(args)) == ("whoami",):
            kwargs["timeout"] = 2.0
        return super().call(tool, args, **kwargs)


def test_a_timeout_skips_the_rest_of_that_tools_calls_with_one_warning(
    tmp_path: Path, fakes: FakeTools
) -> None:
    fakes.hang("ticketctl", "whoami")
    gw = ShortWhoamiGateway(
        env={**isolated_env(fakes.bin.parent), "PATH": str(fakes.bin)},
        call_timeout=5.0,
        stop_grace=0.5,
    )
    payload = probe_with(tmp_path, TWO_BOARDS, gw)
    whoami = [c for c in fakes.calls("ticketctl") if c.command == ("whoami",)]
    # site_check_failed == 1 and probe_calls_skipped == 1 below prove whoami was called and the
    # tool then skipped; the fake may be killed before it logs its start, so 0 is possible
    assert len(whoami) <= 1
    assert codes(payload["warnings"]).count("site_check_failed") == 1
    (skipped,) = [w for w in payload["warnings"] if w["code"] == "probe_calls_skipped"]
    assert skipped["tool"] == "ticketctl" and "1" in skipped["message"]
    assert payload["ok"] is True
    assert any(c.tool == "wtctl" for c in fakes.calls())  # other tools are still checked


def test_a_spawn_failure_skips_the_rest_of_that_tools_calls(
    tmp_path: Path, fakes: FakeTools
) -> None:
    gw = FailingGateway(fakes, "wtctl", ("locate",), "spawn_failed")
    two_repos = BOARD.replace(
        "    repos:\n",
        "    repos:\n      - {match: {label: a}, repo: host.example/org/other, base: main}\n",
    )
    payload = probe_with(tmp_path, two_repos, gw)
    assert codes(payload["warnings"]).count("repo_check_failed") == 1
    assert "probe_calls_skipped" in codes(payload["warnings"])


# 6: version parsing


@pytest.mark.parametrize(
    "text", ["forgectl \uff11.\uff12.\uff13", "1.\u0662.3", "forgectl \u0663.2.1"]
)
def test_non_ascii_digits_are_not_a_version(text: str) -> None:
    assert parse_version(text) is None


@pytest.mark.parametrize(
    ("reported", "problem"),
    [
        ("wtctl 1.2.2-rc1", True),
        ("wtctl 1.2.1", True),
        ("wtctl 1.2.2", False),
        ("wtctl 1.2.2+build5", False),
        ("wtctl 1.2.3-rc1", False),
    ],
)
def test_a_prerelease_of_the_minimum_is_older(
    reported: str,
    problem: bool,
    tmp_path: Path,
    fakes: FakeTools,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(MINIMUM_VERSIONS, "wtctl", "1.2.2")
    tool = version_only(tmp_path, "wtctl", f"echo {reported}")
    cfg = write(tmp_path, BOARD + f"tools: {{wtctl: {tool}}}\n")
    code, out = run(capsys, cfg)
    if problem:
        assert code == 12 and details(out)["problems"][0]["code"] == "tool_too_old"
    else:
        assert code == 0


# 7 and 8: wtctl answers


def test_an_empty_clone_path_is_unresolved(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes.respond("wtctl", "locate", payload={"repo": "r", "clone_path": ""}, validate=False)
    code, envelope = run(capsys, write(tmp_path, BOARD))
    assert code == 12 and codes(details(envelope)["problems"]) == ["repo_unresolved"]


def test_a_message_shows_the_siblings_own_exit_code(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes.fail_exit("wtctl", 20, "locate")
    code, envelope = run(capsys, write(tmp_path, BOARD))
    (problem,) = details(envelope)["problems"]
    assert "sibling exit 20" in problem["message"] and "ticket-work exit" in problem["message"]


# 9: nothing is cut off silently


def truncated(payload: dict[str, Any]) -> list[dict[str, Any]]:
    return [w for w in payload["warnings"] if w["code"] == "probe_truncated"]


def test_projects_that_cannot_be_sent_are_reported(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = write(tmp_path, BOARD.replace("match: {}", "match: {project: '-x --site y'}"))
    _, payload = run(capsys, cfg)
    (warning,) = truncated(payload)
    assert warning["board"] == "main" and "1" in warning["message"]


def test_projects_beyond_the_limit_are_reported(
    tmp_path: Path,
    fakes: FakeTools,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(probe_checks, "MAX_PROJECTS_PER_BOARD", 2)
    rules = "".join(
        f"      - {{match: {{project: P{i}}}, repo: host.example/org/repo, base: main}}\n"
        for i in range(5)
    )
    cfg = write(
        tmp_path,
        BOARD.replace("      - {match: {}, repo: host.example/org/repo, base: main}\n", rules),
    )
    _, payload = run(capsys, cfg)
    (warning,) = truncated(payload)
    assert "3" in warning["message"]
    assert len([c for c in fakes.calls("ticketctl") if c.command == ("sites", "resolve")]) == 2


def test_repositories_beyond_the_limit_are_reported(
    tmp_path: Path,
    fakes: FakeTools,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(probe_checks, "MAX_REPOS_PER_BOARD", 1)
    _, payload = run(capsys, write(tmp_path, TWO_REPOS))
    (warning,) = truncated(payload)
    assert warning["board"] == "main" and "1" in warning["message"]
    assert len(fakes.calls("wtctl")) == 1


def test_hosts_beyond_the_limit_are_reported(
    tmp_path: Path,
    fakes: FakeTools,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(probe_checks, "MAX_HOSTS", 1)
    cfg = write(tmp_path, TWO_REPOS.replace("host.example/org/other", "other.example/org/other"))
    _, payload = run(capsys, cfg)
    assert len(truncated(payload)) == 1
    assert len(fakes.calls("forgectl")) == 1


def test_queue_checks_beyond_the_limit_are_reported(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    checks = [{"name": f"c{i}", "ok": False} for i in range(probe_checks.MAX_QUEUE_CHECKS + 3)]
    fakes.respond(
        "ticket-queue", "validate", payload={"ok": False, "checks": checks}, validate=False, code=12
    )
    _, payload = run(capsys, write(tmp_path, BOARD))
    (warning,) = truncated(payload)
    assert warning["tool"] == "ticket-queue" and "3" in warning["message"]


# 15: wtctl locate exits


@pytest.mark.parametrize("exit_code", [10, 12, 20, 21])
def test_locate_exits_that_start_refuses_are_problems(
    exit_code: int, tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes.fail_exit("wtctl", exit_code, "locate")
    code, envelope = run(capsys, write(tmp_path, BOARD))
    assert code == 12 and codes(details(envelope)["problems"]) == ["repo_unresolved"]


@pytest.mark.parametrize("exit_code", [1, 11])
def test_other_locate_exits_are_warnings(
    exit_code: int, tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes.fail_exit("wtctl", exit_code, "locate")
    code, payload = run(capsys, write(tmp_path, BOARD))
    assert code == 0 and "repo_check_failed" in codes(payload["warnings"])
    assert payload["problems"] == []


# 16: calls the gateway cannot finish


@pytest.mark.parametrize("cause", ["timeout", "output_too_large", "spawn_failed"])
@pytest.mark.parametrize(
    ("tool", "command", "warning"),
    [
        ("ticketctl", ("whoami",), "site_check_failed"),
        ("wtctl", ("locate",), "repo_check_failed"),
        ("forgectl", ("whoami",), "host_login_unresolved"),
        ("ticket-queue", ("validate",), "ticket_queue_validate_failed"),
    ],
)
def test_a_call_the_gateway_cannot_finish_is_a_warning(
    cause: str, tool: str, command: tuple[str, ...], warning: str, tmp_path: Path, fakes: FakeTools
) -> None:
    payload = probe_with(tmp_path, BOARD, FailingGateway(fakes, tool, command, cause))
    assert warning in codes(payload["warnings"])
    assert payload["ok"] is True and payload["problems"] == []


# 10 and 17: sprints resolve


def sprint_calls(fakes: FakeTools) -> list[Any]:
    return [c for c in fakes.calls("ticketctl") if c.command == ("sprints", "resolve")]


def test_sprints_resolve_names_the_selector_site_and_project(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = write(tmp_path, SPRINT_BOARD.replace("match: {}", "match: {project: PROJ}"))
    run(capsys, cfg)
    (call,) = sprint_calls(fakes)
    assert call.argv == (
        "sprints",
        "resolve",
        "open",
        "--site",
        "alpha",
        "--project",
        "PROJ",
        "--json",
    )


def test_sprint_next_is_asked_as_next(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = write(tmp_path, SPRINT_BOARD.replace("sprint: open", "sprint: next"))
    _, payload = run(capsys, cfg)
    (call,) = sprint_calls(fakes)
    assert call.argv[2] == "next"
    assert "sprint_board_missing" not in codes(payload["warnings"])


def test_a_resolved_sprint_gives_no_notice(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    code, payload = run(capsys, write(tmp_path, SPRINT_BOARD))
    assert code == 0 and len(sprint_calls(fakes)) == 1
    assert "sprint_board_missing" not in codes(payload["warnings"])


@pytest.mark.parametrize(
    ("exit_code", "error_code"),
    [(12, "auth_required"), (21, "ambiguous_sprint"), (10, "not_found"), (12, "ambiguous_board")],
)
def test_other_sprint_failures_are_not_the_board_notice(
    exit_code: int,
    error_code: str,
    tmp_path: Path,
    fakes: FakeTools,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fakes.fail_error(
        "ticketctl", exit_code, error_code, "x", command="sprints resolve", validate=False
    )
    code, payload = run(capsys, write(tmp_path, SPRINT_BOARD))
    assert code == 0 and "sprint_board_missing" not in codes(payload["warnings"])
    assert "sprint_board_check_failed" in codes(payload["warnings"])  # said, never silent


# #48: the sprint board that validate reports, and the lower failures of its discovery


def board_entry(payload: dict[str, Any]) -> dict[str, Any]:
    (entry,) = payload["boards"]
    return entry


def test_the_discovered_sprint_board_is_reported(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    _, payload = run(capsys, write(tmp_path, SPRINT_BOARD))
    assert board_entry(payload)["sprint_board"] == {"source": "discovered", "board": "1"}


def test_a_configured_sprint_board_wins_and_is_not_discovered(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    text = SPRINT_BOARD.replace("    repos:", "    sprint_board: Main\n    repos:")
    _, payload = run(capsys, write(tmp_path, text))
    assert board_entry(payload)["sprint_board"] == {"source": "configured", "board": "Main"}
    assert sprint_calls(fakes) == []


def test_offline_validate_reports_only_the_configured_board_and_calls_nothing(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    text = SPRINT_BOARD.replace("    repos:", "    sprint_board: Main\n    repos:")
    code = main(["--json", "--config", write(tmp_path, text), "validate"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert board_entry(payload)["sprint_board"] == {"source": "configured", "board": "Main"}
    code = main(["--json", "--config", write(tmp_path, SPRINT_BOARD, "o2.yaml"), "validate"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 0 and board_entry(payload)["sprint_board"] is None
    assert fakes.calls() == []


def test_a_board_without_a_sprint_rule_has_no_sprint_board(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    _, payload = run(capsys, write(tmp_path, BOARD))
    assert board_entry(payload)["sprint_board"] is None and sprint_calls(fakes) == []


@pytest.mark.parametrize(
    ("exit_code", "error_code", "fields", "notice"),
    [
        (21, "ambiguous_board", {}, "sprint_board_missing"),
        (2, "usage", {"reason": "missing_option"}, "sprint_board_missing"),
        (10, "not_found", {"details": {"option": "board"}}, "sprint_board_not_found"),
        (12, "lookup_incomplete", {}, "sprint_board_lookup_incomplete"),
    ],
)
def test_each_board_lookup_failure_is_a_warning_naming_the_setting(
    exit_code: int,
    error_code: str,
    fields: dict[str, Any],
    notice: str,
    tmp_path: Path,
    fakes: FakeTools,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fakes.fail_error(
        "ticketctl",
        exit_code,
        error_code,
        "x",
        command="sprints resolve",
        validate=error_code == "usage",  # the real ticketctl shape, checked against its schema
        **fields,
    )
    code, payload = run(capsys, write(tmp_path, SPRINT_BOARD))
    assert code == 0 and payload["ok"] is True and payload["problems"] == []
    (warning,) = [w for w in payload["warnings"] if w["code"].startswith("sprint_board_")]
    assert warning["code"] == notice and warning["board"] == "main"
    assert "boards.main.sprint_board" in warning["message"]
    assert board_entry(payload)["sprint_board"] is None
    if notice == "sprint_board_lookup_incomplete":  # a cut-off sprint listing too: neutral text
        assert "numeric" in warning["message"] and "board or sprint lookup" in warning["message"]
    if error_code == "usage":  # start derives the board from the ticket's own project
        assert "start derives" in warning["message"]


@pytest.mark.parametrize("option", ["sprint", None, "other"])
def test_a_sprint_not_found_is_not_a_board_failure(
    option: str | None, tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes.fail_error(
        "ticketctl",
        10,
        "not_found",
        "x",
        command="sprints resolve",
        validate=False,
        details={} if option is None else {"option": option},
    )
    _, payload = run(capsys, write(tmp_path, SPRINT_BOARD))
    assert codes([w for w in payload["warnings"] if w["code"].startswith("sprint_board_")]) == [
        "sprint_board_check_failed"
    ]


@pytest.mark.parametrize("answer", [{"site": "alpha"}, {"site": "alpha", "sprint": {"id": 1}}, []])
def test_an_answer_without_a_board_is_a_warning_not_a_traceback(
    answer: Any, tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes.respond("ticketctl", "sprints resolve", payload=answer, validate=False)
    code, payload = run(capsys, write(tmp_path, SPRINT_BOARD))
    assert code == 0
    assert "sprint_board_check_failed" in codes(payload["warnings"])
    assert board_entry(payload)["sprint_board"] is None


def test_a_sprints_resolve_the_gateway_cannot_finish_is_a_check_failed_warning(
    tmp_path: Path, fakes: FakeTools
) -> None:
    gw = FailingGateway(fakes, "ticketctl", ("sprints", "resolve"), "timeout")
    payload = probe_with(tmp_path, SPRINT_BOARD, gw)
    (warning,) = [w for w in payload["warnings"] if w["code"].startswith("sprint_board_")]
    assert warning["code"] == "sprint_board_check_failed" and warning["board"] == "main"
    assert "timeout" in warning["message"]
    assert board_entry(payload)["sprint_board"] is None and payload["ok"] is True


def test_a_provider_failure_of_sprints_resolve_is_a_check_failed_warning(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes.fail_error("ticketctl", 12, "unavailable", "x", command="sprints resolve", validate=False)
    code, payload = run(capsys, write(tmp_path, SPRINT_BOARD))
    assert code == 0 and "sprint_board_check_failed" in codes(payload["warnings"])
    assert board_entry(payload)["sprint_board"] is None


def test_an_overlong_board_id_is_a_warning_and_the_payload_stays_valid(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    answer = {"site": "alpha", "sprint": {"id": 1, "board": 10**200}}
    fakes.respond("ticketctl", "sprints resolve", payload=answer, validate=False)
    code, payload = run(capsys, write(tmp_path, SPRINT_BOARD))  # validated against validate.json
    assert code == 0 and "sprint_board_check_failed" in codes(payload["warnings"])
    assert board_entry(payload)["sprint_board"] is None


def test_a_numeric_started_sprint_is_never_probed(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    _, payload = run(capsys, write(tmp_path, SPRINT_BOARD.replace("sprint: open", "sprint: 7")))
    assert sprint_calls(fakes) == [] and board_entry(payload)["sprint_board"] is None


def test_the_first_match_project_of_several_is_sent(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    text = SPRINT_BOARD.replace("match: {}", "match: {project: AAA}").replace(
        "    repos:\n",
        "    repos:\n      - {match: {project: BBB}, repo: host.example/org/other, base: main}\n",
    )
    run(capsys, write(tmp_path, text))
    (call,) = sprint_calls(fakes)
    assert call.argv.count("--project") == 1
    assert call.argv[call.argv.index("--project") + 1] == "BBB"  # the first rule of the file


def test_an_unsafe_only_project_is_never_sent(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    text = SPRINT_BOARD.replace("match: {}", "match: {project: '-x --site y'}")
    run(capsys, write(tmp_path, text))
    (call,) = sprint_calls(fakes)
    assert "--project" not in call.argv and "-x --site y" not in call.argv


# 18: duplicates are asked once


def test_duplicate_projects_and_hosts_are_asked_once(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    text = TWO_REPOS.replace("match: {}", "match: {project: PROJ}").replace(
        "match: {label: a}", "match: {project: PROJ}"
    )
    run(capsys, write(tmp_path, text))
    assert len([c for c in fakes.calls("ticketctl") if c.command == ("sites", "resolve")]) == 1
    assert len(fakes.calls("wtctl")) == 2  # two distinct repositories
    hosts = [c for c in fakes.calls("forgectl") if c.command == ("whoami",)]
    assert len(hosts) == 1


# 22: the probe creates no file


def test_probe_creates_no_file_in_the_state_or_config_dirs(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    def tree() -> set[str]:
        roots = [tmp_path / "home", tmp_path / "xdg-config", tmp_path / "xdg-state"]
        return {str(p) for r in roots if r.exists() for p in r.rglob("*")}

    before = tree()
    code, _ = run(capsys, write(tmp_path, BOARD))
    assert code == 0
    assert tree() == before


def test_old_ticketctl_gets_no_project_resolution_calls(
    tmp_path: Path,
    fakes: FakeTools,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(MINIMUM_VERSIONS, "ticketctl", "99.0.0")
    cfg = write(tmp_path, SPRINT_BOARD.replace("match: {}", "match: {project: PROJ}"))
    code, envelope = run(capsys, cfg)
    info = details(envelope)
    assert code == 12 and [p["code"] for p in info["problems"]] == ["tool_too_old"]
    assert "site_resolve_failed" not in codes(info["warnings"])
    assert not [
        c
        for c in fakes.calls("ticketctl")
        if c.command in {("sites", "resolve"), ("sprints", "resolve")}
    ]
