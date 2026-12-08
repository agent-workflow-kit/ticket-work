"""`validate --probe`: tools, sites, boards, hosts and ticket-queue against the fake siblings."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from tests.fakes import FakeTools
from tests.helpers import assert_golden, validate_against
from ticket_work import bundle, gateway, probe_checks
from ticket_work.cli import main
from ticket_work.gateway import Gateway, GatewayError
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
    assert payload["boards"] == [{"name": "main", "site": "alpha", "repos_resolved": 1}]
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
    assert [c.argv[2] for c in resolve] == ["PROJ-1"]


def test_project_that_resolves_elsewhere_warns(
    tmp_path: Path, fakes: FakeTools, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes.respond(
        "ticketctl", "sites resolve", payload={"key": "PROJ-1", "site": "beta", "rule": "project"}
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
    queue = [w for w in payload["warnings"] if w["tool"] == "ticket-queue"]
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


def test_version_flag_is_not_a_write() -> None:
    assert gateway.is_write("ticketctl", ["--version"]) is False
    assert gateway.is_write("ticketctl", ["--version", "transition", "K-1"]) is True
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
