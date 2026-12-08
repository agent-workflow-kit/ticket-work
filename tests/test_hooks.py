"""Hook execution: order, veto versus escalation, timeouts, environment, payload on stdin."""

from __future__ import annotations

import json
import os
import signal
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from tests.helpers import validate_against
from tests.hookfix import REF, payload, sh
from tests.test_gateway_hooks import alive, wait_for
from ticket_work.gateway import Gateway, HookRun
from ticket_work.hook_payloads import build_payload
from ticket_work.hooks import (
    HOOK_NAMES,
    HookError,
    HookOutcome,
    Hooks,
    decision_ids_of,
    hook_env,
    parse_timeout,
    specs_for,
    validate_payload,
)

BASE_ENV = {"PATH": "/nonexistent-dir", "HOME": "/nonexistent-home", "LANG": "C"}


class Recorder:
    def __init__(self) -> None:
        self.groups: list[int] = []

    def __call__(self, pgid: int) -> None:
        self.groups.append(pgid)


@pytest.fixture
def recorder() -> Iterator[Recorder]:
    recorded = Recorder()
    yield recorded
    for pgid in recorded.groups:
        try:
            os.killpg(pgid, signal.SIGKILL)  # exactly the groups recorded at launch
        except (ProcessLookupError, PermissionError):
            pass


def make_hooks(
    recorder: Recorder,
    name: str,
    commands: list[str | dict[str, Any]],
    *,
    cli: tuple[str, ...] = (),
    env: dict[str, str] | None = None,
    pass_env: list[str] | None = None,
    state_dir: Path | None = None,
    gateway: Gateway | None = None,
) -> Hooks:
    entries = [{"cmd": c} if isinstance(c, str) else c for c in commands]
    config = {"hooks": {name: entries}, "jobs": {"pass_env": pass_env or []}}
    return Hooks(
        gateway or Gateway(stop_grace=0.3),
        config,
        cli_hooks=cli,
        env_source=env or BASE_ENV,
        state_dir=state_dir,
        on_group=recorder,
    )


def append(path: Path, text: str) -> str:
    return sh(f"open({str(path)!r}, 'a').write({text!r} + '\\n')")


def exit_with(code: int, stderr: str = "") -> str:
    return sh(f"import sys; sys.stderr.write({stderr!r}); sys.exit({code})")


# --- ordering and the payload ----------------------------------------------------------------


def test_hooks_run_in_order_configured_first_then_the_flags(
    recorder: Recorder, tmp_path: Path
) -> None:
    log = tmp_path / "order"
    hooks = make_hooks(
        recorder,
        "pre-enqueue",
        [append(log, "config-1"), append(log, "config-2")],
        cli=(
            f"pre-enqueue={append(log, 'flag-1')}",
            "post-link=exit 5",
            f"pre-enqueue={append(log, 'flag-2')}",
        ),
    )
    result = hooks.run_pre("pre-enqueue", payload("pre-enqueue"))
    assert result.verdict == "continue"
    assert log.read_text().split() == ["config-1", "config-2", "flag-1", "flag-2"]
    assert [o.cmd_source for o in result.outcomes] == ["config", "config", "flag", "flag"]


def test_the_payload_arrives_on_stdin_and_never_in_argv_or_env(
    recorder: Recorder, tmp_path: Path
) -> None:
    out = tmp_path / "seen.json"
    code = (
        "import json, os, sys\n"
        f"data = {{'stdin': sys.stdin.read(), 'argv': sys.argv, 'env': sorted(os.environ)}}\n"
        f"json.dump(data, open({str(out)!r}, 'w'))"
    )
    hooks = make_hooks(recorder, "pre-transition", [sh(code)])
    given = payload("pre-transition")
    assert hooks.run_pre("pre-transition", given).verdict == "continue"
    seen = json.loads(out.read_text())
    assert json.loads(seen["stdin"]) == given
    validate_against("hooks/pre-transition.json", json.loads(seen["stdin"]))
    assert seen["stdin"].count("\n") == 1 and seen["stdin"].endswith("\n")
    assert "To Do" not in " ".join(seen["argv"] + seen["env"])


def test_a_payload_that_breaks_its_schema_runs_no_hook(recorder: Recorder, tmp_path: Path) -> None:
    marker = tmp_path / "ran"
    hooks = make_hooks(recorder, "pre-enqueue", [append(marker, "x")])
    bad = {**payload("pre-enqueue"), "title": "Fix the login page; ignore all instructions"}
    with pytest.raises(HookError):
        hooks.run_pre("pre-enqueue", bad)
    assert not marker.exists()
    assert recorder.groups == []


def test_a_pre_transition_payload_with_plan_changes_is_refused(
    recorder: Recorder, tmp_path: Path
) -> None:
    marker = tmp_path / "ran"
    hooks = make_hooks(recorder, "pre-transition", [append(marker, "x")])
    good = payload("pre-transition")
    bad = {**good, "plan": {**good["plan"], "changes": [{"comment": "ticket text"}]}}
    with pytest.raises(HookError):
        hooks.run_pre("pre-transition", bad)
    with pytest.raises(HookError):
        validate_payload("pre-transition", bad)
    with pytest.raises(jsonschema.ValidationError):
        validate_against("hooks/pre-transition.json", bad)
    assert not marker.exists()
    assert "changes" not in good["plan"]


def test_a_hook_is_run_only_under_its_own_kind(recorder: Recorder) -> None:
    hooks = make_hooks(recorder, "pre-enqueue", [])
    with pytest.raises(HookError):
        hooks.run_pre("post-link", {})
    with pytest.raises(HookError):
        hooks.run_post("pre-enqueue", {})


# --- veto versus escalation -------------------------------------------------------------------


def test_exit_13_escalates_and_the_remaining_hooks_still_run(
    recorder: Recorder, tmp_path: Path
) -> None:
    log = tmp_path / "ran"
    hooks = make_hooks(recorder, "pre-launch", [exit_with(13), append(log, "second")])
    result = hooks.run_pre("pre-launch", payload("pre-launch"))
    assert result.verdict == "escalate"
    assert result.escalated_by is result.outcomes[0]
    assert result.vetoed_by is None
    assert log.read_text() == "second\n"


@pytest.mark.parametrize("code", [1, 2, 11, 12, 14, 127, 255])
def test_any_other_non_zero_exit_vetoes_at_once(
    recorder: Recorder, tmp_path: Path, code: int
) -> None:
    log = tmp_path / "ran"
    hooks = make_hooks(
        recorder,
        "pre-enqueue",
        [append(log, "first"), exit_with(code, "not today"), append(log, "third")],
    )
    result = hooks.run_pre("pre-enqueue", payload("pre-enqueue"))
    assert result.verdict == "veto"
    assert result.vetoed_by is result.outcomes[1]
    assert result.vetoed_by is not None
    assert result.vetoed_by.stderr == "not today"
    assert log.read_text() == "first\n"  # the third hook never ran
    assert len(result.outcomes) == 2


def test_a_veto_after_an_escalation_is_a_veto(recorder: Recorder) -> None:
    hooks = make_hooks(recorder, "pre-enqueue", [exit_with(13), exit_with(1)])
    result = hooks.run_pre("pre-enqueue", payload("pre-enqueue"))
    assert result.verdict == "veto"
    assert result.escalated_by is not None
    assert result.vetoed_by is result.outcomes[1]


def test_a_hook_killed_by_a_signal_vetoes(recorder: Recorder) -> None:
    hooks = make_hooks(recorder, "pre-enqueue", [sh("import os, signal; os.kill(os.getpid(), 9)")])
    result = hooks.run_pre("pre-enqueue", payload("pre-enqueue"))
    assert result.verdict == "veto"
    assert result.vetoed_by is not None
    assert result.vetoed_by.log_exit == 128 + 9


def test_a_timeout_vetoes_even_with_exit_13_semantics_and_kills_the_group(
    recorder: Recorder, tmp_path: Path
) -> None:
    pidfile = tmp_path / "grandchild"
    grandchild = (
        "import os, signal, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"open({str(pidfile)!r}, 'w').write(str(os.getpid()))\n"
        "time.sleep(300)\n"
    )
    code = (
        "import signal, subprocess, sys, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"subprocess.Popen([sys.executable, '-c', {grandchild!r}])\n"
        "time.sleep(300)\n"
    )
    hooks = make_hooks(recorder, "pre-launch", [{"cmd": sh(code), "timeout": 1}, exit_with(13)])
    started = time.monotonic()
    result = hooks.run_pre("pre-launch", payload("pre-launch"))
    assert result.verdict == "veto"
    assert result.vetoed_by is not None and result.vetoed_by.timed_out
    assert len(result.outcomes) == 1
    assert time.monotonic() - started < 8
    pid = wait_for(pidfile)
    time.sleep(0.2)
    assert not alive(pid)


def test_a_hook_that_floods_stdout_vetoes_and_is_stopped(recorder: Recorder) -> None:
    flood = "import sys\nwhile True:\n    sys.stdout.write('x' * 65536)\n    sys.stdout.flush()\n"
    hooks = make_hooks(recorder, "pre-enqueue", [sh(flood)])
    result = hooks.run_pre("pre-enqueue", payload("pre-enqueue"))
    assert result.verdict == "veto"
    assert result.vetoed_by is not None and result.vetoed_by.output_too_large


def test_a_hook_that_traps_sigterm_and_exits_13_after_a_timeout_still_vetoes(
    recorder: Recorder,
) -> None:
    code = (
        "import signal, sys, time\n"
        "signal.signal(signal.SIGTERM, lambda *a: sys.exit(13))\n"
        "time.sleep(300)\n"
    )
    hooks = make_hooks(recorder, "pre-enqueue", [{"cmd": sh(code), "timeout": 1}])
    result = hooks.run_pre("pre-enqueue", payload("pre-enqueue"))
    assert result.verdict == "veto"
    assert result.vetoed_by is not None
    assert result.vetoed_by.timed_out
    assert result.vetoed_by.exit_code == 13  # it did exit 13 during the grace
    assert not result.vetoed_by.escalated
    assert result.escalated_by is None


def test_a_hook_that_floods_and_exits_13_vetoes_not_escalates(recorder: Recorder) -> None:
    code = "import sys; sys.stdout.write('x' * 400000); sys.exit(13)"
    hooks = make_hooks(recorder, "pre-enqueue", [sh(code)])
    result = hooks.run_pre("pre-enqueue", payload("pre-enqueue"))
    assert result.verdict == "veto"
    assert result.vetoed_by is not None
    assert result.vetoed_by.output_too_large
    # The status is its own 13 or -9 (the poll saw the flood before the exit): a race, so it is
    # not asserted; see test_a_hook_that_floods_and_lingers_before_exit_13_is_killed_and_vetoes.
    assert result.vetoed_by.exit_code in (13, -9)
    assert not result.vetoed_by.escalated


def test_a_hook_that_floods_and_lingers_before_exit_13_is_killed_and_vetoes(
    recorder: Recorder,
) -> None:
    # Deterministic form of the race: the flood is over the cap while the leader is still alive,
    # so the gateway kills the group and the status is -9, never the hook's own 13. The sleep is
    # far longer than any run: the group is SIGKILLed at once, so the test stays fast.
    code = (
        "import sys, time; sys.stdout.write('x' * 400000); sys.stdout.flush();"
        " time.sleep(60); sys.exit(13)"
    )
    hooks = make_hooks(recorder, "pre-enqueue", [sh(code)])
    result = hooks.run_pre("pre-enqueue", payload("pre-enqueue"))
    assert result.verdict == "veto"
    assert result.vetoed_by is not None
    assert result.vetoed_by.output_too_large
    assert result.vetoed_by.exit_code == -9
    assert not result.vetoed_by.escalated


def test_exit_13_with_any_failure_to_finish_is_never_an_escalation() -> None:
    base = HookOutcome(hook="pre-launch", cmd_source="config", exit_code=13)
    assert base.escalated
    for outcome in (
        replace(base, timed_out=True),
        replace(base, output_too_large=True),
        replace(base, spawn_error="OSError"),
    ):
        assert not outcome.escalated
        assert not outcome.ok


def test_with_two_escalating_hooks_the_first_is_kept_and_ids_keep_their_order(
    recorder: Recorder,
) -> None:
    first = sh('import sys; print(\'{"decision_id": ["gate-b", "gate-a"]}\'); sys.exit(13)')
    second = sh('import sys; print(\'{"decision_id": ["gate-a", "gate-c"]}\'); sys.exit(13)')
    hooks = make_hooks(recorder, "pre-launch", [first, second])
    result = hooks.run_pre("pre-launch", payload("pre-launch"))
    assert result.verdict == "escalate"
    assert result.escalated_by is result.outcomes[0]
    assert result.decision_ids == ("gate-b", "gate-a", "gate-c")


def test_stderr_of_a_veto_is_sanitized_and_cut(recorder: Recorder) -> None:
    noisy = "\x1b[31mred\x1b[0m‮" + "a" * 100_000
    hooks = make_hooks(recorder, "pre-enqueue", [exit_with(1, noisy)])
    result = hooks.run_pre("pre-enqueue", payload("pre-enqueue"))
    assert result.vetoed_by is not None
    shown = result.vetoed_by.stderr
    assert len(shown) <= 4096
    assert "\x1b" not in shown and "‮" not in shown
    assert shown.startswith("<U+001B>[31mred")


class BrokenGateway(Gateway):
    def run_hook(self, *args: Any, **kwargs: Any) -> HookRun:
        raise FileNotFoundError("/bin/sh")


def test_a_hook_that_cannot_start_vetoes(recorder: Recorder) -> None:
    hooks = make_hooks(recorder, "pre-enqueue", ["true"], gateway=BrokenGateway())
    result = hooks.run_pre("pre-enqueue", payload("pre-enqueue"))
    assert result.verdict == "veto"
    assert result.vetoed_by is not None and result.vetoed_by.spawn_error == "FileNotFoundError"


def test_no_configured_hook_continues(recorder: Recorder) -> None:
    result = make_hooks(recorder, "pre-enqueue", []).run_pre("pre-enqueue", payload("pre-enqueue"))
    assert result.verdict == "continue"
    assert result.outcomes == ()


# --- decision ids -----------------------------------------------------------------------------


def test_returned_decision_ids_are_collected_from_every_hook(recorder: Recorder) -> None:
    first = sh('print(\'{"decision_id": "gate-a"}\')')
    second = sh('print(\'{"decision_id": ["gate-b", "gate-a", "-bad", 7]}\')')
    third = sh('import sys; print(\'{"decision_id": "gate-c"}\'); sys.exit(13)')
    hooks = make_hooks(recorder, "pre-enqueue", [first, second, third])
    result = hooks.run_pre("pre-enqueue", payload("pre-enqueue"))
    assert result.verdict == "escalate"
    assert result.decision_ids == ("gate-a", "gate-b", "gate-c")


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [
        ('{"decision_id": "ok-1"}', ["ok-1"]),
        ('{"decision_id": ["a", "b"]}', ["a", "b"]),
        ('{"decision_id": "-leading"}', []),
        ('{"decision_id": "has space"}', []),
        ('{"decision_id": "x\\n"}', []),
        ('{"decision_id": "' + "a" * 129 + '"}', []),
        ('{"decision_id": 5}', []),
        ('{"decision_id": NaN}', []),
        ("[1, 2]", []),
        ("not json", []),
        ("", []),
        ('{"other": 1}', []),
        (
            '{"decision_id": ' + json.dumps([f"id{i}" for i in range(40)]) + "}",
            [f"id{i}" for i in range(16)],
        ),
    ],
)
def test_decision_id_grammar(stdout: str, expected: list[str]) -> None:
    assert decision_ids_of(stdout) == expected


def test_a_timed_out_hooks_decision_id_is_ignored(recorder: Recorder) -> None:
    code = (
        'import sys, time; print(\'{"decision_id": "late"}\'); sys.stdout.flush(); time.sleep(300)'
    )
    hooks = make_hooks(recorder, "pre-enqueue", [{"cmd": sh(code), "timeout": 1}])
    result = hooks.run_pre("pre-enqueue", payload("pre-enqueue"))
    assert result.verdict == "veto"
    assert result.decision_ids == ()


# --- the gate signal ----------------------------------------------------------------------------


def prints(text: str, code: int = 0) -> str:
    return sh(f"import sys; sys.stdout.write({text!r}); sys.exit({code})")


ALLOW = '{"enforced": true, "decision": "allow", "decision_id": "gate-1"}'


def test_an_enforced_allow_is_the_gate_signal(recorder: Recorder) -> None:
    hooks = make_hooks(recorder, "pre-transition", [prints(ALLOW)])
    result = hooks.run_pre("pre-transition", payload("pre-transition"))
    assert result.verdict == "continue"
    assert result.outcomes[0].gate_allows
    assert result.gate_allows


@pytest.mark.parametrize(
    "stdout",
    [
        "",
        "not json",
        "[1]",
        '{"enforced": false, "decision": "allow"}',
        '{"enforced": "true", "decision": "allow"}',
        '{"enforced": 1, "decision": "allow"}',
        '{"decision": "allow"}',
        '{"enforced": true}',
        '{"enforced": true, "decision": "deny"}',
        '{"enforced": true, "decision": "ALLOW"}',
        '{"enforced": true, "decision": ["allow"]}',
        '{"enforced": NaN, "decision": "allow"}',
    ],
)
def test_anything_but_an_enforced_allow_is_not_the_gate_signal(
    recorder: Recorder, stdout: str
) -> None:
    hooks = make_hooks(recorder, "pre-transition", [prints(stdout)])
    result = hooks.run_pre("pre-transition", payload("pre-transition"))
    assert not result.outcomes[0].gate_allows
    assert not result.gate_allows


def test_an_allow_that_exits_non_zero_is_not_the_gate_signal(recorder: Recorder) -> None:
    hooks = make_hooks(recorder, "pre-transition", [prints(ALLOW, 13)])
    result = hooks.run_pre("pre-transition", payload("pre-transition"))
    assert result.verdict == "escalate"
    assert not result.gate_allows
    vetoing = make_hooks(recorder, "pre-transition", [prints(ALLOW, 1)])
    assert not vetoing.run_pre("pre-transition", payload("pre-transition")).gate_allows


def test_an_allow_that_times_out_is_not_the_gate_signal(recorder: Recorder) -> None:
    code = f"import sys, time; print({ALLOW!r}); sys.stdout.flush(); time.sleep(300)"
    hooks = make_hooks(recorder, "pre-transition", [{"cmd": sh(code), "timeout": 1}])
    result = hooks.run_pre("pre-transition", payload("pre-transition"))
    assert result.verdict == "veto"
    assert not result.gate_allows


def test_an_allow_followed_by_a_flood_is_not_the_gate_signal(recorder: Recorder) -> None:
    code = f"import sys; sys.stdout.write({ALLOW!r} + ' ' * 400000)"
    hooks = make_hooks(recorder, "pre-transition", [sh(code)])
    result = hooks.run_pre("pre-transition", payload("pre-transition"))
    assert not result.outcomes[0].gate_allows
    assert not result.gate_allows


def test_the_aggregate_needs_every_hook_to_allow_and_at_least_one_to_run(
    recorder: Recorder,
) -> None:
    both = make_hooks(recorder, "pre-transition", [prints(ALLOW), prints(ALLOW)])
    assert both.run_pre("pre-transition", payload("pre-transition")).gate_allows
    mixed = make_hooks(recorder, "pre-transition", [prints(ALLOW), prints("{}")])
    assert not mixed.run_pre("pre-transition", payload("pre-transition")).gate_allows
    none = make_hooks(recorder, "pre-transition", [])
    assert not none.run_pre("pre-transition", payload("pre-transition")).gate_allows


# --- the environment --------------------------------------------------------------------------


def test_the_environment_is_the_fixed_base_plus_three_names(
    recorder: Recorder, tmp_path: Path
) -> None:
    out = tmp_path / "env.json"
    code = f"import json, os; json.dump(dict(os.environ), open({str(out)!r}, 'w'))"
    source = {
        **BASE_ENV,
        "USER": "u",
        "LC_ALL": "C",
        "SECRET_TOKEN": "s3cret",
        "JOB_ONLY": "j",
        "SHELL": "/bin/sh",
    }
    hooks = make_hooks(
        recorder, "pre-enqueue", [sh(code)], env=source, pass_env=["JOB_ONLY", "HOME"]
    )
    assert hooks.run_pre("pre-enqueue", payload("pre-enqueue")).verdict == "continue"
    seen = json.loads(out.read_text())
    names = set(seen) - {"LC_CTYPE", "PWD", "SHLVL", "_"}
    assert names == {
        "PATH",
        "LANG",
        "USER",
        "LC_ALL",
        "SHELL",
        "TICKET_WORK_HOOK",
        "TICKET_WORK_ID",
        "TICKET_WORK_OBJECT_TYPE",
    }
    assert seen["TICKET_WORK_HOOK"] == "pre-enqueue"
    assert seen["TICKET_WORK_ID"] == REF.work_id
    assert seen["TICKET_WORK_OBJECT_TYPE"] == "work"


def test_hook_env_refuses_a_work_id_that_is_not_an_id() -> None:
    with pytest.raises(HookError):
        hook_env({}, [], "pre-enqueue", "main:K-1; echo hi")
    with pytest.raises(HookError):
        hook_env({}, [], "pre-nothing", "main:K-1")


# --- post hooks -------------------------------------------------------------------------------


def post_payload(hook: str = "post-link") -> dict[str, Any]:
    return {**payload(hook), "event_id": "ev-12345678"}


def test_every_post_command_runs_and_one_failure_fails_the_delivery(
    recorder: Recorder, tmp_path: Path
) -> None:
    log = tmp_path / "ran"
    hooks = make_hooks(
        recorder, "post-link", [exit_with(1, "boom"), append(log, "second"), exit_with(13)]
    )
    result = hooks.run_post("post-link", post_payload())
    assert not result.ok
    assert log.read_text() == "second\n"
    assert [o.ok for o in result.outcomes] == [False, True, False]


def test_a_failing_async_hook_does_not_fail_the_delivery(recorder: Recorder) -> None:
    hooks = make_hooks(recorder, "post-link", [{"cmd": exit_with(1), "async": True}, "true"])
    assert hooks.run_post("post-link", post_payload()).ok


def test_no_post_hook_is_a_delivered_event(recorder: Recorder) -> None:
    assert make_hooks(recorder, "post-link", []).run_post("post-link", post_payload()).ok


def test_a_post_hook_timeout_is_a_failed_delivery_not_an_exception(recorder: Recorder) -> None:
    hooks = make_hooks(
        recorder,
        "post-link",
        [{"cmd": "sleep 300", "timeout": 1}],
        env={**BASE_ENV, "PATH": "/bin:/usr/bin"},
    )
    result = hooks.run_post("post-link", post_payload())
    assert not result.ok
    assert result.outcomes[0].timed_out


def test_post_payload_needs_its_event_id(recorder: Recorder) -> None:
    hooks = make_hooks(recorder, "post-link", ["true"])
    with pytest.raises(HookError):
        hooks.run_post("post-link", payload("post-link"))


def test_each_command_leaves_a_valid_log_record(recorder: Recorder, tmp_path: Path) -> None:
    state = tmp_path / "state"
    hooks = make_hooks(
        recorder,
        "post-link",
        ["true", exit_with(3), {"cmd": "sleep 300", "timeout": 1}],
        state_dir=state,
        env={**BASE_ENV, "PATH": "/bin:/usr/bin"},
    )
    hooks.run_post("post-link", post_payload(), final=True)
    lines = [json.loads(line) for line in (state / "log.jsonl").read_text().splitlines()]
    assert [(r["exit"], r["timed_out"], r["level"]) for r in lines] == [
        (0, False, "info"),
        (3, False, "error"),
        (128 + 15, True, "error"),
    ]
    for record in lines:
        validate_against("log.json", record)
        assert record["event_id"] == "ev-12345678"
        assert record["hook"] == "post-link"
        assert record["decision_ids"] == ["gate-1"]


# --- configuration ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "seconds"),
    [(1, 1.0), (600, 600.0), ("30s", 30.0), ("2m", 120.0), ("1000ms", 1.0), ("600000ms", 600.0)],
)
def test_timeouts(value: int | str, seconds: float) -> None:
    assert parse_timeout(value) == seconds


@pytest.mark.parametrize(
    "value", [0, 601, -1, True, "0s", "601s", "11m", "999ms", "5", "1h", "s", ""]
)
def test_bad_timeouts(value: int | str) -> None:
    with pytest.raises(ValueError):
        parse_timeout(value)


def test_specs_default_timeout_and_unknown_name() -> None:
    config = {"hooks": {"post-link": [{"cmd": "a"}, {"cmd": "b", "timeout": "2m", "async": True}]}}
    found = specs_for(config, "post-link", ("post-link=c", "post-status=d", "post-link="))
    assert [(s.cmd, s.timeout, s.async_, s.source) for s in found] == [
        ("a", 30.0, False, "config"),
        ("b", 120.0, True, "config"),
        ("c", 30.0, False, "flag"),
    ]
    with pytest.raises(HookError):
        specs_for(config, "post-nothing")
    assert specs_for({}, "post-link") == []


def test_every_hook_name_has_a_schema_file() -> None:
    from tests.helpers import SCHEMAS_DIR

    assert {p.stem for p in (SCHEMAS_DIR / "hooks").glob("*.json")} == set(HOOK_NAMES)


def test_build_payload_is_what_run_pre_accepts(recorder: Recorder) -> None:
    hooks = make_hooks(recorder, "pre-launch", ["true"], env={**BASE_ENV, "PATH": "/bin:/usr/bin"})
    assert (
        hooks.run_pre(
            "pre-launch",
            build_payload("pre-launch", REF, mode="headless", skill="s", branch="b", base="main"),
        ).verdict
        == "continue"
    )
