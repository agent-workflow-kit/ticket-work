"""The jobsctl job of a start: its ``add`` flags (Start order step 11), and the comparison of an
existing job under the unique key with the job those flags would create (steps 5 and 11).

One function builds the argv, one compares: the dry-run of step 5 and the real ``add`` of step 11
use the same ``JobSpec``, so "an existing job of ours" means the same thing in both. Nothing here
starts a process; ``start.py`` makes the calls through the gateway.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import durations

OWNER_LABEL = "owner=ticket-work"
# Variables that are passed to the job when set (the state and config roots of this invocation).
PASSED_VARIABLES = ("XDG_STATE_HOME", "XDG_CONFIG_HOME")


class JobSpecError(ValueError):
    """A value that cannot be a jobsctl argument."""


def unique_key(work_id: str) -> str:
    return f"ticket:{work_id}"


def executable_argv(argv0: str, module_run: bool) -> list[str]:
    """The program the job runs: the real path of the ``ticket-work`` executable, or (for a run
    as ``python -m ticket_work``, which has no single executable) the interpreter and module."""
    import sys

    if not module_run and Path(argv0).name == "ticket-work":
        return [os.path.realpath(argv0)]
    return [os.path.realpath(sys.executable), "-m", "ticket_work"]


@dataclass(frozen=True)
class JobSpec:
    """Everything ``jobsctl add`` is given for one start."""

    work_id: str
    key: str
    queue: str
    cwd: str
    kill_grace: str
    pass_env: tuple[str, ...]
    env: Mapping[str, str]
    command: tuple[str, ...]
    actor: str
    decision_ids: tuple[str, ...] = ()

    @property
    def unique_key(self) -> str:
        return unique_key(self.work_id)

    @property
    def labels(self) -> tuple[str, ...]:
        return (f"ticket={self.key}", OWNER_LABEL)

    @property
    def kill_grace_seconds(self) -> int:
        delta = durations.parse_duration(self.kill_grace)
        if delta is None:
            raise JobSpecError("jobs.kill_grace is not a duration")
        return int(delta.total_seconds())

    def add_args(self, *, dry_run: bool = False) -> list[str]:
        args = [
            "add",
            "--queue",
            self.queue,
            "--unique-key",
            self.unique_key,
            "--max-retries",
            "0",
            "--timeout",
            "none",
            "--cwd",
            self.cwd,
            "--kill-grace",
            self.kill_grace,
        ]
        for label in self.labels:
            args += ["--label", label]
        for name in self.pass_env:
            args += ["--pass-env", name]
        for name, value in self.env.items():
            args += ["--env", f"{name}={value}"]
        args += ["--actor", self.actor]
        for decision_id in self.decision_ids:
            args += [f"--decision-id={decision_id}"]
        if dry_run:
            args.append("--dry-run")
        args += ["--json", "--", *self.command, "_job", self.work_id]
        return args


def build_spec(
    *,
    work_id: str,
    key: str,
    queue: str,
    state_dir: Path,
    kill_grace: str,
    pass_env: Sequence[str],
    executable: Sequence[str],
    config_path: str | None,
    actor: str,
    decision_ids: Sequence[str] = (),
    environ: Mapping[str, str] | None = None,
) -> JobSpec:
    source = os.environ if environ is None else environ
    env = {name: source[name] for name in PASSED_VARIABLES if source.get(name)}
    command = [*executable]
    if config_path is not None:
        command += ["--config", os.path.abspath(config_path)]
    return JobSpec(
        work_id=work_id,
        key=key,
        queue=queue,
        cwd=str(state_dir / "jobs"),
        kill_grace=kill_grace,
        pass_env=tuple(pass_env),
        env=env,
        command=tuple(command),
        actor=actor,
        decision_ids=tuple(decision_ids),
    )


def ours(job: Mapping[str, Any]) -> bool:
    """A job that carries the ``owner=ticket-work`` label."""
    labels = job.get("labels")
    return isinstance(labels, list) and OWNER_LABEL in labels  # pyright: ignore[reportUnknownVariableType]


def job_matches(job: Any, spec: JobSpec) -> bool:
    """Whether the whole job object equals the one ``spec`` creates, field by field: labels,
    argv, queue, cwd, timeout, retries, kill grace, env, ``--pass-env`` names and unique key."""
    if not isinstance(job, dict):
        return False
    data: dict[str, Any] = job  # pyright: ignore[reportUnknownVariableType]
    effective = data.get("effective")
    if not isinstance(effective, dict):
        return False
    argv = [*spec.command, "_job", spec.work_id]
    return (
        data.get("unique_key") == spec.unique_key
        and data.get("queue") == spec.queue
        and data.get("cwd") == spec.cwd
        and data.get("argv") == argv
        and sorted(data.get("labels") or []) == sorted(spec.labels)
        and sorted(data.get("pass_env") or []) == sorted(spec.pass_env)
        and dict(data.get("env") or {}) == dict(spec.env)
        and effective.get("timeout") is None  # pyright: ignore[reportUnknownMemberType]
        and effective.get("max_retries") == 0  # pyright: ignore[reportUnknownMemberType]
        and effective.get("kill_grace") == spec.kill_grace_seconds  # pyright: ignore[reportUnknownMemberType]
    )
