"""The jobsctl job of a start: the add flags and the comparison with an existing job."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.startfix import job_for
from ticket_work import jobspec

WORK_ID = "main:DEMO-2"


def spec(tmp_path: Path, **over: Any) -> jobspec.JobSpec:
    args: dict[str, Any] = {
        "work_id": WORK_ID,
        "key": "DEMO-2",
        "queue": "tickets",
        "state_dir": tmp_path / "state",
        "kill_grace": "120s",
        "pass_env": ["TOKEN"],
        "executable": ["/usr/bin/ticket-work"],
        "config_path": None,
        "actor": "human:t",
        "decision_ids": ["d-1"],
        "environ": {"XDG_STATE_HOME": "/s", "XDG_CONFIG_HOME": "/c", "OTHER": "x"},
    }
    args.update(over)
    return jobspec.build_spec(**args)


def argv_of(s: jobspec.JobSpec) -> tuple[str, ...]:
    return ("add", *s.add_args()[1:])


def test_the_add_flags_follow_the_interface(tmp_path: Path) -> None:
    args = spec(tmp_path).add_args()
    assert args[:1] == ["add"] and args[args.index("--") :] == [
        "--",
        "/usr/bin/ticket-work",
        "_job",
        WORK_ID,
    ]
    flags = args[: args.index("--")]
    pairs = list(zip(flags[1::2], flags[2::2], strict=False))
    assert ("--unique-key", "ticket:main:DEMO-2") in pairs and ("--max-retries", "0") in pairs
    assert ("--timeout", "none") in pairs and ("--kill-grace", "120s") in pairs
    assert ("--label", "ticket=DEMO-2") in pairs and ("--label", "owner=ticket-work") in pairs
    assert ("--pass-env", "TOKEN") in pairs and ("--actor", "human:t") in pairs
    assert ("--env", "XDG_STATE_HOME=/s") in pairs and ("--env", "XDG_CONFIG_HOME=/c") in pairs
    assert ("--cwd", str(tmp_path / "state" / "jobs")) in pairs
    assert (
        "--decision-id=d-1" in flags and "--yes" not in args and "--override-escalation" not in args
    )


def test_the_env_entries_are_passed_only_when_the_variables_are_set(tmp_path: Path) -> None:
    args = spec(tmp_path, environ={"XDG_STATE_HOME": "/s"}).add_args()
    assert "XDG_STATE_HOME=/s" in args and not any(a.startswith("XDG_CONFIG_HOME") for a in args)
    assert "--env" not in spec(tmp_path, environ={}).add_args()


def test_a_config_path_is_forwarded_as_an_absolute_path(tmp_path: Path) -> None:
    args = spec(tmp_path, config_path="c.yaml").add_args()
    tail = args[args.index("--") :]
    assert tail[1:4] == ["/usr/bin/ticket-work", "--config", str(Path("c.yaml").resolve())]


def test_the_dry_run_flag_comes_before_the_separator(tmp_path: Path) -> None:
    args = spec(tmp_path).add_args(dry_run=True)
    assert args.index("--dry-run") < args.index("--")


def test_a_job_made_from_the_same_flags_matches(tmp_path: Path) -> None:
    s = spec(tmp_path)
    job = job_for(argv_of(s))
    assert jobspec.ours(job) and jobspec.job_matches(job, s)


@pytest.mark.parametrize(
    "change",
    [
        lambda j: j.update(queue="other"),
        lambda j: j.update(labels=["ticket=DEMO-2"]),
        lambda j: j.update(labels=[*j["labels"], "extra=1"]),
        lambda j: j.update(env={"XDG_STATE_HOME": "/elsewhere"}),
        lambda j: j.update(pass_env=[]),
        lambda j: j.update(argv=[*j["argv"], "extra"]),
        lambda j: j.update(cwd="/elsewhere"),
        lambda j: j.update(unique_key="ticket:other:K-1"),
        lambda j: j["effective"].update(kill_grace=7),
        lambda j: j["effective"].update(max_retries=1),
        lambda j: j["effective"].update(timeout=30),
        lambda j: j.update(effective=None),
    ],
)
def test_a_job_that_differs_in_any_one_field_does_not_match(tmp_path: Path, change: Any) -> None:
    s = spec(tmp_path)
    job = job_for(argv_of(s))
    change(job)
    assert jobspec.job_matches(job, s) is False


def test_a_job_that_is_not_an_object_never_matches(tmp_path: Path) -> None:
    assert jobspec.job_matches(None, spec(tmp_path)) is False
    assert jobspec.job_matches([], spec(tmp_path)) is False


def test_an_unusable_kill_grace_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(jobspec.JobSpecError):
        spec(tmp_path, kill_grace="soon").kill_grace_seconds  # noqa: B018


def test_the_executable_is_the_real_path_or_the_module(tmp_path: Path) -> None:
    link = tmp_path / "ticket-work"
    target = tmp_path / "real"
    target.write_text("", encoding="utf-8")
    link.symlink_to(target)
    assert jobspec.executable_argv(str(link)) == [str(target.resolve())]
    assert jobspec.executable_argv("/x/__main__.py")[1:] == ["-m", "ticket_work"]


@pytest.mark.parametrize(
    "labels", [None, [], ["ticket=DEMO-2"], ["owner=someone-else"], "owner=ticket-work", {"a": 1}]
)
def test_a_job_without_our_owner_label_is_not_ours(labels: Any) -> None:
    assert jobspec.ours({"labels": labels}) is False
    assert jobspec.ours({}) is False


def test_a_job_with_our_owner_label_is_ours() -> None:
    assert jobspec.ours({"labels": ["ticket=DEMO-2", "owner=ticket-work"]}) is True


def test_an_empty_state_or_config_variable_is_not_passed(tmp_path: Path) -> None:
    args = spec(tmp_path, environ={"XDG_STATE_HOME": "", "XDG_CONFIG_HOME": ""}).add_args()
    assert "--env" not in args
    only_state = spec(tmp_path, environ={"XDG_STATE_HOME": "/s", "XDG_CONFIG_HOME": ""}).add_args()
    assert "XDG_STATE_HOME=/s" in only_state
    assert not any(a.startswith("XDG_CONFIG_HOME") for a in only_state)
