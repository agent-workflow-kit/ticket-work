"""The runner of the captured actions (no Textual): a fake gateway for the mapping, the real
gateway for one child of this tool. Runs with and without the extra."""

from __future__ import annotations

import os
import signal
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from ticket_work.browse import actions, children
from ticket_work.gateway import Gateway, GatewayError, HookRun

SRC = str(Path(__file__).resolve().parent.parent / "src")


def hook(**changes: Any) -> HookRun:
    base: dict[str, Any] = {
        "argv": ("python",),
        "exit_code": 0,
        "stdout": "{}",
        "stderr": "",
        "timed_out": False,
        "output_too_large": False,
        "pgid": 1,
        "cancelled": False,
    }
    base.update(changes)
    return HookRun(**base)


class FakeGateway(Gateway):
    """Records what the runner asked for; answers with a scripted run or raises."""

    def __init__(self, answer: HookRun | Exception) -> None:
        super().__init__()
        self.answer = answer
        self.calls: list[dict[str, Any]] = []

    def run_self(  # type: ignore[override]
        self,
        args: Sequence[str],
        *,
        stdin: str | None,
        timeout: float,
        env: Mapping[str, str],
        output_cap: int,
        cancel: Callable[[], bool] | None = None,
        on_group: Callable[[int], None] | None = None,
    ) -> HookRun:
        self.calls.append(
            {
                "args": list(args),
                "stdin": stdin,
                "timeout": timeout,
                "env": dict(env),
                "cap": output_cap,
                "cancel": cancel,
            }
        )
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def never() -> bool:
    return False


def test_the_bounds_are_the_documented_ones() -> None:
    assert actions.CHILD_SECONDS == 120.0 and actions.OUTPUT_CAP == 1024 * 1024
    fake = FakeGateway(hook())
    children.gateway_runner(fake, {"A": "1"})(["x"], None, never)
    call = fake.calls[0]
    assert call["timeout"] == 120.0 and call["cap"] == 1024 * 1024


def test_the_runner_passes_the_vector_stdin_cancel_and_the_explicit_environment() -> None:
    fake = FakeGateway(hook(stdout='{"a": 1}', stderr="e", exit_code=20))
    env = {"PATH": "/x", "HOME": "/h"}
    run = children.gateway_runner(fake, env)
    stop = never
    outcome = run(["--json", "resume"], "the answer", stop)
    call = fake.calls[0]
    assert call["args"] == ["--json", "resume"] and call["stdin"] == "the answer"
    assert call["env"] == env and call["cancel"] is stop
    assert outcome == actions.Outcome(20, '{"a": 1}', "e")
    env["INJECTED"] = "1"  # the caller's dict changing later changes nothing
    run(["x"], None, never)
    assert "INJECTED" not in fake.calls[1]["env"]


@pytest.mark.parametrize(
    ("run", "field"),
    [
        (hook(timed_out=True, exit_code=-15), "timed_out"),
        (hook(output_too_large=True, exit_code=-9), "too_large"),
        (hook(cancelled=True, exit_code=-15), "cancelled"),
    ],
)
def test_a_stopped_child_is_reported_with_no_exit_code_and_no_raw_output(
    run: HookRun, field: str
) -> None:
    run = HookRun(**{**run.__dict__, "stdout": "RAW", "stderr": "RAW"})
    outcome = children.gateway_runner(FakeGateway(run), {})(["x"], None, never)
    assert outcome.exit_code is None and getattr(outcome, field) is True
    assert outcome.stdout == outcome.stderr == ""


@pytest.mark.parametrize(
    "failure", [FileNotFoundError("x"), PermissionError("x"), GatewayError("x"), OSError("x")]
)
def test_a_child_that_cannot_start_is_an_outcome_not_an_exception(failure: Exception) -> None:
    outcome = children.gateway_runner(FakeGateway(failure), {})(["x"], None, never)
    assert outcome.start_error == type(failure).__name__ and outcome.exit_code is None


def test_a_real_child_of_this_tool_runs_in_its_own_group() -> None:
    groups: list[int] = []

    class Spy(Gateway):
        def run_self(self, args: Sequence[str], **kwargs: Any) -> HookRun:  # type: ignore[override]
            result = super().run_self(args, on_group=groups.append, **kwargs)
            return result

    env = {"PATH": "/nonexistent-dir", "PYTHONPATH": SRC}
    try:
        outcome = children.gateway_runner(Spy(stop_grace=0.3), env, timeout=60.0)(
            ["--version"], None, never
        )
    finally:
        for pgid in groups:
            try:
                os.killpg(pgid, 0)  # only a group that still exists is signalled
                os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
    assert outcome.exit_code == 0 and outcome.stdout.startswith("ticket-work")
    assert len(groups) == 1 and groups[0] != os.getpgrp()


def test_the_environment_is_the_one_given_and_holds_no_row_text() -> None:
    """The runner has no way to put a title in the environment: it is fixed when the runner is
    made, and a vector built from a hostile row carries no title either."""
    from tests.test_browse_model import HOSTILE_TITLES, row

    fake = FakeGateway(hook())
    env = {"PATH": "/x", "HOME": "/h"}
    run = children.gateway_runner(fake, env)
    forward = actions.Forward(actor="human:alex")
    for title in HOSTILE_TITLES:
        item = row(1, title=title)
        spec = actions.Spec("prune", item["id"], dry_run=True)
        run(actions.argv(spec, forward), None, never)
    assert all(call["env"] == env for call in fake.calls)
    for call in fake.calls:
        blob = "\x00".join(call["args"]) + "\x00".join(call["env"].values())
        assert "\x1b" not in blob and "[@click" not in blob


def test_only_the_runner_starts_this_tool_as_a_child() -> None:
    """B-1: the one place that starts a child of this tool is the runner of ``browse``, over the
    one gateway entry (the boundary test keeps every other process call out of ``src``)."""
    src = Path(__file__).resolve().parent.parent / "src" / "ticket_work"
    users = sorted(
        str(path.relative_to(src))
        for path in src.rglob("*.py")
        if "run_self" in path.read_text(encoding="utf-8")
    )
    assert users == ["browse/children.py", "gateway.py"]
