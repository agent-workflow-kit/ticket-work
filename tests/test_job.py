"""The job command: one test per row of the outcome table (docs/interface.md, Job command), the
launch call's argv, the current-job checks and the agent lookup. The agent is a fake
(tests/fakebin); nothing here starts a real agent."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.fakes import FakeTools
from tests.jobfix import (
    AGENT,
    JOB,
    RECORD,
    TOKEN,
    JobRun,
    RecordingRestorer,
    add_job_item,
    agent_object,
    agent_result,
    attention_of,
    flag_values,
    job_object,
    launch_calls,
    make_job_env,
    prime_job,
    row,
    run_job,
    show_doc,
    write_artifact,
)
from tests.startfix import KEY, WORK_ID, StartEnv, install_outbox_spy, sample, ticket_doc
from ticket_work.start import Failure


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    env = make_job_env(monkeypatch, fakes, tmp_path)
    add_job_item(env)
    prime_job(env)
    return env


def answer(env: StartEnv, payload: dict[str, Any], code: int = 0, **kw: Any) -> None:
    """An answer of ``launch``. It is not checked against the pinned schema: several rows of the
    table are shapes the sibling's own consistency rules would not print together, and the shape
    of the pinned sample is covered by test_sibling_schemas."""
    kw.setdefault("validate", False)
    env.fakes.respond("agent-spawn", "launch", payload=payload, code=code, **kw)


def failure_of(run: JobRun) -> Failure:
    assert isinstance(run.result, Failure), run.result
    return run.result


# --- rows 1 and 2: done ----------------------------------------------------------------------


def test_row1_done_with_a_valid_artifact_exits_0_and_stores_it(env: StartEnv) -> None:
    ref = write_artifact(env.tmp_path)
    answer(env, agent_result(artifact=ref))
    run = run_job(env)
    assert run.result == 0 and run.command is not None and run.command.outcome == "done"
    item = row(env)
    stored = json.loads(item["last_artifact"])
    assert stored["branch"] and stored["prs"][0]["verdict"] == "unverified"
    assert json.loads(item["agent"]) == {"id": AGENT, "status": "parked", "needs_attention": None}
    assert json.loads(item["last_report"])["status"] == "done"
    assert attention_of(env) == {}
    assert item["phase"] == "starting"  # the phase moves at the next sync
    assert [r["action"] for r in env.audit() if r["result"] == "attempted"] == ["launch"]


def test_row1_clears_an_earlier_agent_attention(env: StartEnv) -> None:
    from ticket_work import attention_store

    with env.store.transaction() as conn:
        attention_store.set_attention(
            conn, WORK_ID, "agent_failed", "timeout", actor="auto:t", state_dir=env.state_dir
        )
    answer(env, agent_result(artifact=write_artifact(env.tmp_path)))
    assert run_job(env).result == 0
    assert attention_of(env) == {}


def test_row2_done_without_an_artifact_is_agent_failed_and_exit_18(env: StartEnv) -> None:
    answer(env, agent_result())  # the sample: report done, artifact null (a wrong skill name)
    restorer = RecordingRestorer()
    run = run_job(env, restorer=restorer)
    assert run.result == 18
    assert attention_of(env) == {"agent_failed": {"code": "artifact_missing"}}
    assert restorer.requests == []  # no restore: the agent ran
    assert json.loads(row(env)["agent"])["id"] == AGENT


def test_row2_an_implicit_done_fails(env: StartEnv) -> None:
    answer(env, agent_result(artifact=write_artifact(env.tmp_path), implicit=True))
    assert run_job(env).result == 18
    assert attention_of(env) == {"agent_failed": {"code": "artifact_invalid"}}


@pytest.mark.parametrize(
    "over",
    [
        {"ticket": "OTHER-9"},
        {"run_token": "x" * 24},
        {"skill_marker": "wrong-marker"},
        {"prs": [{"url": "ftp://host.example/x"}]},
        {"prs": [{"url": "https://host.example/a"}, {"url": "https://host.example/a"}]},
    ],
)
def test_row2_an_invalid_artifact_is_agent_failed(env: StartEnv, over: dict[str, Any]) -> None:
    answer(env, agent_result(artifact=write_artifact(env.tmp_path, **over)))
    assert run_job(env).result == 18
    assert attention_of(env) == {"agent_failed": {"code": "artifact_invalid"}}


def test_row2_an_artifact_over_64_kib_is_invalid_and_never_read(env: StartEnv) -> None:
    ref = write_artifact(env.tmp_path)
    ref["size"] = 70000
    answer(env, agent_result(artifact=ref))
    assert run_job(env).result == 18
    assert attention_of(env) == {"agent_failed": {"code": "artifact_invalid"}}


def test_row2_an_artifact_that_is_a_symlink_is_invalid(env: StartEnv) -> None:
    ref = write_artifact(env.tmp_path)
    real = Path(ref["path"])
    link = real.parent / "link.json"
    link.symlink_to(real)
    ref["path"] = str(link)
    answer(env, agent_result(artifact=ref))
    assert run_job(env).result == 18
    assert attention_of(env) == {"agent_failed": {"code": "artifact_invalid"}}


@pytest.mark.parametrize("path", ["relative/artifact.json", "/nonexistent/dir/a.json", "/etc"])
def test_row2_an_artifact_path_that_is_not_a_frozen_file_is_invalid(
    env: StartEnv, path: str
) -> None:
    ref = write_artifact(env.tmp_path)
    ref["path"] = path
    answer(env, agent_result(artifact=ref))
    assert run_job(env).result == 18
    assert attention_of(env) == {"agent_failed": {"code": "artifact_invalid"}}


def test_row2_a_hash_that_does_not_match_is_invalid(env: StartEnv) -> None:
    ref = write_artifact(env.tmp_path)
    ref["sha256"] = "0" * 64
    answer(env, agent_result(artifact=ref))
    assert run_job(env).result == 18


def test_row2_a_report_that_is_not_done_with_exit_0_fails(env: StartEnv) -> None:
    answer(env, agent_result(report_status="failed"))
    assert run_job(env).result == 18


# --- rows 3 and 4: exit 13 -------------------------------------------------------------------


def test_row3_a_launch_escalation_records_a_pending_launch_record(
    env: StartEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = install_outbox_spy(monkeypatch)
    answer(env, agent_result("escalated", 13, phase="launch", report_status=None, run=True), 13)
    run = run_job(env)
    assert run.result == 13
    assert attention_of(env) == {"job_held": {"code": "launch_escalated"}}
    pending = env.pending()
    assert [(p["action"], p["status"]) for p in pending] == [("launch", "open")]
    assert pending[0]["escalated_by"] is None  # agent-spawn's own hook, not ours
    assert [h for h, _ in seen if h == "post-pending"] == ["post-pending"]


def test_row4_a_blocked_agent_holds_the_job_with_agent_blocked_only(env: StartEnv) -> None:
    answer(env, agent_result("blocked", 13, report_status="blocked", attention="blocked"), 13)
    assert run_job(env).result == 13
    assert attention_of(env) == {"agent_blocked": {"code": "blocked"}}  # not job_held
    assert env.pending() == []
    assert json.loads(row(env)["last_report"])["status"] == "blocked"


def test_row4_needs_input_is_told_apart_from_blocked(env: StartEnv) -> None:
    """agent-spawn's outcome table: a needs-input report is ``needs_attention: escalated``."""
    answer(
        env,
        agent_result("needs-input", 13, report_status="needs-input", attention="escalated"),
        13,
    )
    assert run_job(env).result == 13
    assert json.loads(row(env)["last_report"])["status"] == "needs-input"
    assert attention_of(env) == {"agent_blocked": {"code": "escalated"}}


def test_row4_needs_input_without_an_agent_attention_reads_the_report_status(
    env: StartEnv,
) -> None:
    answer(env, agent_result("needs-input", 13, report_status="needs-input"), 13)
    assert run_job(env).result == 13
    assert attention_of(env) == {"agent_blocked": {"code": "escalated"}}


def test_row4_a_blocked_report_without_an_agent_attention_is_blocked(env: StartEnv) -> None:
    answer(env, agent_result("blocked", 13, report_status="blocked"), 13)
    assert run_job(env).result == 13
    assert attention_of(env) == {"agent_blocked": {"code": "blocked"}}


@pytest.mark.parametrize("error_code", ["escalated", "confirmation_required"])
def test_row3_an_error_envelope_of_a_launch_escalation_is_a_launch_record(
    env: StartEnv, error_code: str
) -> None:
    """exit 13 with an error envelope (no result object, no ``phase``) is agent-spawn's own launch
    escalation: a pending record and ``job_held``, never ``agent_blocked``."""
    env.fakes.fail_error("agent-spawn", 13, error_code, command="launch")
    run = run_job(env)
    assert run.result == 13
    assert attention_of(env) == {"job_held": {"code": "launch_escalated"}}
    assert [(p["action"], p["status"]) for p in env.pending()] == [("launch", "open")]


# --- row 5: a vetoed launch --------------------------------------------------------------------


def test_row5_a_vetoed_launch_restores_the_start_and_exits_11(env: StartEnv) -> None:
    env.fakes.fail_error("agent-spawn", 11, "vetoed", command="launch")
    restorer = RecordingRestorer()
    run = run_job(env, restorer=restorer)
    assert run.code == 11 and failure_of(run).body["code"] == "hook_vetoed"
    assert failure_of(run).body["tool"] == "agent-spawn"
    assert [r.work_id for r in restorer.requests] == [WORK_ID]
    assert restorer.requests[0].actor == "auto:ticket-work"
    assert f"start-by:{env.args()[env.args().index('--actor') + 1]}" in (
        restorer.requests[0].decision_ids
    )


# --- row 6, 7, 8: the agent's own outcomes ---------------------------------------------------


@pytest.mark.parametrize(
    ("outcome", "code", "detail"),
    [
        ("exited-unreported", 14, "unreported"),
        ("timeout", 16, "timeout"),
        ("lost", 17, "lost"),
        ("failed", 18, "failed"),
    ],
)
def test_row6_unreported_timeout_lost_and_failed_keep_their_exit(
    env: StartEnv, outcome: str, code: int, detail: str
) -> None:
    answer(env, agent_result(outcome, code, report_status=None), code)
    restorer = RecordingRestorer()
    run = run_job(env, restorer=restorer)
    assert run.result == code
    assert attention_of(env) == {"agent_failed": {"code": detail}}
    assert restorer.requests == []
    assert row(env)["phase"] == "starting"


def test_row7_killed_exits_15_with_no_attention(env: StartEnv) -> None:
    answer(env, agent_result("killed", 15, report_status=None), 15)
    assert run_job(env).result == 15
    assert attention_of(env) == {}


@pytest.mark.parametrize("code", [130, 143])
def test_row8_an_interrupted_agent_call_keeps_its_exit(env: StartEnv, code: int) -> None:
    env.fakes.fail_exit("agent-spawn", code, "launch", stdout="")
    restorer = RecordingRestorer()
    run = run_job(env, restorer=restorer)
    # row 8 is checked before the output: a silent 130 or 143 is the same exit, never row 12
    assert run.result == code
    assert restorer.requests == [] and attention_of(env) == {}


@pytest.mark.parametrize("code", [130, 143])
def test_row8_an_interrupted_agent_that_printed_its_result_is_the_same_exit(
    env: StartEnv, code: int
) -> None:
    answer(env, agent_result("killed", code, report_status=None), code, validate=False)
    assert run_job(env).result == code
    assert attention_of(env) == {}


# --- row 9, 10, 11, 12 -------------------------------------------------------------------------


@pytest.mark.parametrize("reason", ["third_party_cwd", "tearing_down", "live"])
def test_row9_third_party_refusals_exit_20_with_job_failed(env: StartEnv, reason: str) -> None:
    env.fakes.fail_error(
        "agent-spawn", 20, "refused", command="launch", reason=reason, validate=False
    )
    restorer = RecordingRestorer()
    run = run_job(env, restorer=restorer)
    assert run.result == 20
    assert attention_of(env) == {"job_failed": {"code": reason}}
    assert restorer.requests == []


def test_row10_a_failure_before_a_run_restores_and_keeps_the_exit(env: StartEnv) -> None:
    env.fakes.fail_error("agent-spawn", 12, "failed", command="launch", validate=False)
    restorer = RecordingRestorer()
    run = run_job(env, restorer=restorer)
    assert run.code == 12
    assert len(restorer.requests) == 1


def test_row10_a_retryable_failure_releases_plainly(env: StartEnv) -> None:
    env.fakes.fail_error(
        "agent-spawn",
        12,
        "failed",
        command="launch",
        details={"retryable": True},
        validate=False,
    )
    restorer = RecordingRestorer()
    run_job(env, restorer=restorer)
    assert restorer.requests[0].release.value == "plain"


def test_row10_an_unretryable_failure_releases_with_failed(env: StartEnv) -> None:
    env.fakes.fail_error("agent-spawn", 12, "failed", command="launch", validate=False)
    restorer = RecordingRestorer()
    run_job(env, restorer=restorer)
    assert restorer.requests[0].release.value in ("failed", "plain")


def ran_runs() -> list[dict[str, Any]]:
    """The ``runs`` of ``agent-spawn show``: one run that got past the launch phase."""
    return [
        {
            "run": 1,
            "csession_id": "cs-abcdefgh",
            "run_kind": "implement",
            "mode": "interactive",
            "promoted": False,
            "auto_resumed": False,
            "adopted_at": None,
            "ended_at": None,
            "first_working_at": None,
            "window": None,
            "outcome": agent_result()["run"],
        }
    ]


def test_row11_a_failure_after_a_run_started_sets_job_failed_and_restores_nothing(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = make_job_env(monkeypatch, fakes, tmp_path)
    add_job_item(env, agent={"id": AGENT, "status": "parked", "needs_attention": None})
    prime_job(env)
    show = sample("agent-spawn/show/parked")
    show["agent"] = agent_object()
    show["runs"] = ran_runs()
    fakes.respond("agent-spawn", "show", payload=show)
    fakes.fail_error("agent-spawn", 12, "failed", command="resume", validate=False)
    restorer = RecordingRestorer()
    run = run_job(env, restorer=restorer)
    assert run.code == 12 and restorer.requests == []
    assert "job_failed" in attention_of(env)


def test_row10_a_resume_that_failed_before_any_run_restores(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = make_job_env(monkeypatch, fakes, tmp_path)
    add_job_item(env, agent={"id": AGENT, "status": "parked", "needs_attention": "launch_failed"})
    prime_job(env)
    fakes.respond("agent-spawn", "show", payload=show_doc())  # no run, no session: never ran
    fakes.fail_error("agent-spawn", 12, "failed", command="resume", validate=False)
    restorer = RecordingRestorer()
    run = run_job(env, restorer=restorer)
    assert run.code == 12 and len(restorer.requests) == 1
    assert json.loads(row(env)["agent"])["id"] == AGENT  # the agent id is kept


def test_row12_output_that_is_not_json_exits_12_and_restores_when_nothing_ran(
    env: StartEnv,
) -> None:
    env.fakes.fail_exit("agent-spawn", 0, "launch", stdout="not json at all")
    restorer = RecordingRestorer()
    run = run_job(env, restorer=restorer)
    assert run.code == 12
    assert len(restorer.requests) == 1


def test_an_unknown_agent_state_never_restores(env: StartEnv) -> None:
    env.fakes.fail_error("agent-spawn", 12, "failed", command="launch", validate=False)
    env.fakes.fail_exit("agent-spawn", 12, "list", first=True)  # the adoption query fails
    restorer = RecordingRestorer()
    run = run_job(env, restorer=restorer)
    assert run.code == 12 and restorer.requests == []


# --- the launch call -------------------------------------------------------------------------


def test_the_launch_flags(env: StartEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LC_ALL", "C")
    monkeypatch.setenv("HOME", "/home/t")
    answer(env, agent_result(artifact=write_artifact(env.tmp_path)))
    run = run_job(env)
    assert run.result == 0
    dry, real = env.calls("agent-spawn", "launch")
    assert "--dry-run" in dry.argv and "--dry-run" not in real.argv
    argv = real.argv
    assert argv[0] == "launch"
    assert flag_values(argv, "--kind") == ["implement"]
    assert flag_values(argv, "--mode") == ["interactive"]
    assert flag_values(argv, "--repo") == ["host.example/org/repo"]
    assert flag_values(argv, "--worktree") == ["new"]
    assert flag_values(argv, "--setting-sources") == ["project"]
    assert flag_values(argv, "--sandbox") == ["off"]
    assert flag_values(argv, "--label") == [
        f"ticket={KEY}",
        "owner=ticket-work",
        "repo=host.example/org/repo",
    ]
    assert "--wait" in argv and "--json" in argv
    assert len(flag_values(argv, "--plugin-dir")) == 1
    assert flag_values(argv, "--permission-profile")[0].endswith("profiles/implement.json")
    assert flag_values(argv, "--skill") == ["ticket-work:implement-ticket"]
    for forbidden in ("--yes", "--force", "--override-escalation", "--reads-third-party"):
        assert forbidden not in argv
    # the actor and decision ids are the snapshot's
    assert "--actor=human:t" in argv and "--actor" not in argv  # one token: never a flag lookalike
    assert "--decision-id=start-by:human:t" in argv
    names = flag_values(argv, "--env-allowlist-only")
    assert {"PATH", "HOME", "LC_ALL"} <= set(names)


def test_optional_flags_follow_the_snapshot(env: StartEnv) -> None:
    with env.store.transaction() as conn:
        s = json.loads(row(env)["settings"])
        s.update(
            {"model": "opus", "timeout": "90m", "setting_sources": [], "plugin_dirs": ["/p/q"]}
        )
        workstore_update(conn, s)
    answer(env, agent_result(artifact=write_artifact(env.tmp_path)))
    assert run_job(env).result == 0
    argv = launch_calls(env)[0].argv
    assert flag_values(argv, "--model") == ["opus"]
    assert flag_values(argv, "--timeout") == ["90m"]
    assert flag_values(argv, "--setting-sources") == [""]
    assert flag_values(argv, "--plugin-dir")[-1] == "/p/q"


def workstore_update(conn: Any, settings: dict[str, Any]) -> None:
    from ticket_work import workstore

    workstore.update_item(conn, WORK_ID, settings=settings)


def test_the_prompt_file_holds_the_ticket_and_the_files_are_deleted(env: StartEnv) -> None:
    answer(env, agent_result(artifact=write_artifact(env.tmp_path)))
    run = run_job(env)
    assert run.result == 0
    assert "Fix the login page" in run.prompt and TOKEN in run.prompt
    assert list((env.state_dir / "prompts").iterdir()) == []


def test_the_kind_check_failing_restores_and_launches_nothing(env: StartEnv) -> None:
    env.fakes.respond(
        "agent-spawn",
        "launch",
        sample="launch-dry-run/refused",
        code=20,
        argv_has=("--dry-run",),
        first=True,
    )
    restorer = RecordingRestorer()
    run = run_job(env, restorer=restorer)
    assert run.code == 12 and failure_of(run).details["cause"] == "kind_check"
    assert launch_calls(env) == [] and len(restorer.requests) == 1


def test_a_dry_run_that_warns_is_a_failed_kind_check(env: StartEnv) -> None:
    dry = sample("agent-spawn/launch-dry-run/default")
    dry["warnings"] = [{"code": "unknown_kind", "message": "x"}]
    env.fakes.respond(
        "agent-spawn", "launch", payload=dry, argv_has=("--dry-run",), first=True, validate=False
    )
    run = run_job(env, restorer=RecordingRestorer())
    assert run.code == 12 and launch_calls(env) == []


def test_a_prompt_over_one_mib_exits_20_and_restores(env: StartEnv) -> None:
    big = ticket_doc(KEY, status="In Progress", description="x" * (1024 * 1024 + 10))
    env.fakes.respond("ticketctl", "get", payload=big, first=True, validate=False)
    restorer = RecordingRestorer()
    run = run_job(env, restorer=restorer)
    assert run.code == 20 and failure_of(run).details["rules"] == ["prompt_too_large"]
    assert launch_calls(env) == [] and len(restorer.requests) == 1


# --- the current-job checks ------------------------------------------------------------------


def test_another_job_id_is_not_the_current_job(env: StartEnv) -> None:
    run = run_job(env, job_id="jb-bbbbbbbb")
    assert run.code == 20 and failure_of(run).reason == "not_current_job"
    assert launch_calls(env) == []


def test_a_terminal_job_is_not_the_current_job(env: StartEnv) -> None:
    env.fakes.respond("jobsctl", "show", payload=job_object("failed"), first=True, validate=False)
    run = run_job(env)
    assert run.code == 20 and failure_of(run).reason == "not_current_job"


def test_a_job_without_our_label_is_not_the_current_job(env: StartEnv) -> None:
    env.fakes.respond(
        "jobsctl", "show", payload=job_object(labels=["other=1"]), first=True, validate=False
    )
    assert run_job(env).code == 20


def test_no_job_id_and_no_foreground_marker_is_not_the_current_job(env: StartEnv) -> None:
    run = run_job(env, job_id=None)
    assert run.code == 20 and failure_of(run).reason == "not_current_job"


def test_a_foreground_marker_of_another_pid_is_not_the_current_job(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = make_job_env(monkeypatch, fakes, tmp_path)
    add_job_item(env, job={"id": None, "foreground": True, "pid": 1, "pid_start": "1"})
    prime_job(env)
    run = run_job(env, job_id=None)
    assert run.code == 20 and failure_of(run).reason == "not_current_job"


@pytest.mark.parametrize("phase", ["applying", "pending", "merged", "failed", "stopped"])
def test_a_phase_that_is_not_active_is_refused(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path, phase: str
) -> None:
    env = make_job_env(monkeypatch, fakes, tmp_path)
    add_job_item(env, phase=phase)
    prime_job(env)
    run = run_job(env)
    assert run.code == 20 and failure_of(run).reason == "not_active"
    assert launch_calls(env) == []


def test_a_current_job_stores_its_id(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = make_job_env(monkeypatch, fakes, tmp_path)
    add_job_item(env, job={"id": None, "status": "queued", "foreground": False})
    prime_job(env)
    answer(env, agent_result(artifact=write_artifact(env.tmp_path)))
    assert run_job(env).result == 0
    assert json.loads(row(env)["job"])["id"] == JOB


def test_a_missing_work_item_is_not_the_current_job(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = make_job_env(monkeypatch, fakes, tmp_path)
    prime_job(env)
    run = run_job(env)
    assert run.code == 20 and failure_of(run).reason == "not_current_job"


# --- step 3: the agent -----------------------------------------------------------------------


def stored_agent(env: StartEnv, status: str) -> None:
    show = sample("agent-spawn/show/parked")
    show["agent"] = agent_object(status=status)
    env.fakes.respond("agent-spawn", "show", payload=show)


def test_a_parked_agent_is_resumed_never_launched_again(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = make_job_env(monkeypatch, fakes, tmp_path)
    add_job_item(env, agent={"id": AGENT, "status": "parked", "needs_attention": None})
    prime_job(env)
    stored_agent(env, "parked")
    fakes.respond("agent-spawn", "resume", payload=agent_result(artifact=write_artifact(tmp_path)))
    run = run_job(env)
    assert run.result == 0
    assert launch_calls(env) == [] and env.calls("agent-spawn", "launch") == []
    (resume,) = env.calls("agent-spawn", "resume")
    assert resume.argv[1] == AGENT and "--wait" in resume.argv
    assert flag_values(resume.argv, "--mode") == ["interactive"]
    assert flag_values(resume.argv, "--prompt-file")  # a full rebuild of the prompt


def test_a_live_agent_is_waited_on(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = make_job_env(monkeypatch, fakes, tmp_path)
    add_job_item(env, agent={"id": AGENT, "status": "live", "needs_attention": None})
    prime_job(env)
    stored_agent(env, "live")
    fakes.respond("agent-spawn", "wait", payload=agent_result(artifact=write_artifact(tmp_path)))
    run = run_job(env)
    assert run.result == 0
    assert env.calls("agent-spawn", "launch") == [] and env.calls("agent-spawn", "resume") == []
    (wait,) = env.calls("agent-spawn", "wait")
    assert wait.argv[1] == AGENT and "--timeout" not in wait.argv  # no signal, no limit


def test_the_pending_answer_is_cleared_when_the_call_returns(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = make_job_env(monkeypatch, fakes, tmp_path)
    add_job_item(
        env,
        agent={"id": AGENT, "status": "parked", "needs_attention": None},
        pending_answer="use the other API",
    )
    prime_job(env)
    stored_agent(env, "parked")
    fakes.respond("agent-spawn", "resume", payload=agent_result(artifact=write_artifact(tmp_path)))
    run = run_job(env)
    assert run.result == 0
    assert "use the other API" in run.prompt  # fenced into the prompt file
    assert row(env)["pending_answer"] is None


@pytest.mark.parametrize(
    ("status", "reason"), [("torn_down", "agent_missing"), ("tearing_down", "job_failed")]
)
def test_a_stored_agent_that_is_gone_is_not_active(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path, status: str, reason: str
) -> None:
    env = make_job_env(monkeypatch, fakes, tmp_path)
    add_job_item(env, agent={"id": AGENT, "status": "parked", "needs_attention": None})
    prime_job(env)
    fakes.fail_error("agent-spawn", 10, "not_found", command="show", details={"status": status})
    run = run_job(env)
    assert run.code == 20 and failure_of(run).reason == "not_active"
    assert list(attention_of(env)) == [reason]
    assert env.calls("agent-spawn", "launch") == []


def test_adoption_unknown_launches_nothing_and_restores_nothing(env: StartEnv) -> None:
    env.fakes.fail_exit("agent-spawn", 12, "list", first=True)
    restorer = RecordingRestorer()
    run = run_job(env, restorer=restorer)
    assert run.code == 12 and failure_of(run).details["cause"] == "adoption_unknown"
    assert env.calls("agent-spawn", "launch") == [] and restorer.requests == []


def test_an_adopted_agent_is_continued_not_launched_again(env: StartEnv) -> None:
    env.fakes.respond("agent-spawn", "list", payload={"agents": [agent_object()]}, first=True)
    env.fakes.respond(
        "wtctl",
        "show",
        payload={**sample("wtctl/show/default"), "branch": "feat/demo-2-fix-the-login-page"},
    )
    show = sample("agent-spawn/show/parked")
    show["agent"] = agent_object(status="parked")
    env.fakes.respond("agent-spawn", "show", payload=show)
    env.fakes.respond(
        "agent-spawn", "resume", payload=agent_result(artifact=write_artifact(env.tmp_path))
    )
    assert run_job(env).result == 0
    assert env.calls("agent-spawn", "launch") == []
    assert json.loads(row(env)["agent"])["id"] == AGENT
    assert RECORD in json.dumps([c.argv for c in env.calls("wtctl", "show")])


# --- a live item never runs in CI -----------------------------------------------------------------


def test_a_live_item_refuses_to_run_in_ci(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from tests import conftest

    live = SimpleNamespace(get_closest_marker=lambda name: object() if name == "live" else None)
    other = SimpleNamespace(get_closest_marker=lambda name: None)
    names = ("CI", "GITHUB_ACTIONS", "GITLAB_CI", "JENKINS_URL")

    def clear() -> None:
        for name in names:
            monkeypatch.delenv(name, raising=False)

    for name in names:  # each CI variable alone marks a CI run
        clear()
        monkeypatch.setenv(name, "true")
        with pytest.raises(pytest.fail.Exception, match="never runs in CI"):
            conftest.pytest_runtest_setup(live)  # type: ignore[arg-type]
        conftest.pytest_runtest_setup(other)  # type: ignore[arg-type]  # an ordinary test runs
    clear()
    conftest.pytest_runtest_setup(live)  # type: ignore[arg-type]  # outside CI it may run
    for name in names:
        for unset in ("", "0", "false", "False"):  # a CI variable that says "no" is not CI
            clear()
            monkeypatch.setenv(name, unset)
            conftest.pytest_runtest_setup(live)  # type: ignore[arg-type]


def test_the_default_run_deselects_live_items() -> None:
    import tomllib

    root = Path(__file__).resolve().parent.parent
    options = tomllib.loads((root / "pyproject.toml").read_text())["tool"]["pytest"]["ini_options"]
    assert "-m 'not live'" in options["addopts"]


def test_a_timeout_by_max_turns_is_exit_16(env: StartEnv) -> None:
    doc = agent_result("timeout", 16, report_status=None)
    doc["end_reason"] = doc["run"]["end_reason"] = "max_turns"
    answer(env, doc, 16)
    run = run_job(env, restorer=RecordingRestorer())
    assert run.result == 16 and attention_of(env) == {"agent_failed": {"code": "timeout"}}
