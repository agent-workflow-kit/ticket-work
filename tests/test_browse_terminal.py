"""The terminal children of ``browse`` without Textual and without a process: the vectors of
``s S u c x X``, the model's keys and pickers, the status after a child and the runner's mapping.
Runs with and without the extra (docs/design/browse-tui.md, A-2, A-4, B-1, B-3, B-4)."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import pytest

from tests.helpers import assert_golden
from tests.test_browse_model import HOSTILE_TITLES, NOW, row
from ticket_work import cli
from ticket_work.browse import actions, children, keys, model
from ticket_work.browse.actions import Forward, TerminalOutcome, TerminalSpec
from ticket_work.gateway import Gateway, GatewayError, TerminalRun

ACTOR = "human:alex"
FORWARD = Forward(actor=ACTOR)
ID = "jira:PROJ-1"
PENDING = "pd-abcdefgh"
SIZE = (100, 30)


def specs() -> dict[str, TerminalSpec]:
    return {
        "sync": TerminalSpec("sync", ID),
        "restart": TerminalSpec("restart", ID),
        "resume": TerminalSpec("resume", ID),
        "stop": TerminalSpec("stop", ID),
        "confirm": TerminalSpec("confirm", ID, PENDING),
        "reject": TerminalSpec("reject", ID, PENDING),
    }


# --- the vectors -------------------------------------------------------------------------------


def test_terminal_argv_goldens() -> None:
    lines = [
        f"{name}: {json.dumps(actions.terminal_argv(s, FORWARD))}" for name, s in specs().items()
    ]
    full = Forward(
        actor="human:me", config_path="/etc/tw.yaml", decision_ids=("d1", "d2"), verbose=True
    )
    lines.append(f"forwarded: {json.dumps(actions.terminal_argv(TerminalSpec('stop', ID), full))}")
    quiet = Forward(actor="human:me", quiet=True)
    lines.append(f"quiet: {json.dumps(actions.terminal_argv(TerminalSpec('sync', ID), quiet))}")
    for hostile in ("-x", "--yes"):  # a leading - is a legal work id: it stays after --
        for name in ("sync", "restart", "resume", "stop"):
            same = TerminalSpec(specs()[name].kind, hostile)
            lines.append(f"{hostile} {name}: {json.dumps(actions.terminal_argv(same, FORWARD))}")
    assert_golden("browse_terminal_argv.txt", "\n".join(lines) + "\n")


@pytest.mark.parametrize("name", list(specs()))
def test_every_terminal_argv_parses_with_the_real_parser(name: str) -> None:
    spec = specs()[name]
    parsed = cli.build_parser().parse_args(actions.terminal_argv(spec, FORWARD))
    assert parsed.command == spec.command
    assert parsed.actor == ACTOR
    assert parsed.json is False  # the command talks to the human
    assert parsed.dry_run is False
    assert parsed.yes is False  # the command asks its own question (B-3)
    assert (parsed.id if spec.pending_id else parsed.key) == (spec.pending_id or ID)


def test_the_flags_are_never_passed_and_the_actor_is_the_resolved_one() -> None:
    forward = Forward(actor="human:sam", decision_ids=("d1",), verbose=True)
    for spec in specs().values():
        words = actions.terminal_argv(spec, forward)
        for banned in ("--yes", "-y", "--json", "--dry-run", "--override-escalation", "--force"):
            assert banned not in words
        assert "--actor=human:sam" in words and "--decision-id=d1" in words
        assert words.index("--") == len(words) - 2  # one id, after --, last


def test_the_terminal_set_is_closed_and_inside_the_allowed_commands() -> None:
    assert set(actions.TERMINAL_COMMANDS) <= set(actions.ALLOWED_COMMANDS)
    assert set(actions.TERMINAL_COMMANDS) == {
        "sync",
        "start",
        "resume",
        "stop",
        "confirm",
        "reject",
    }
    for spec in specs().values():
        assert spec.command in actions.TERMINAL_COMMANDS
    with pytest.raises(ValueError):
        TerminalSpec("export", ID).command  # noqa: B018
    for command in ("link", "unlink", "prune", "_job", "cron", "export", "validate"):
        assert command not in actions.TERMINAL_COMMANDS


@pytest.mark.parametrize(
    "spec",
    [
        TerminalSpec("sync", ""),
        TerminalSpec("sync", "a b"),
        TerminalSpec("sync", "x\ny"),
        TerminalSpec("sync", "x" * 129),
        TerminalSpec("sync", ID, PENDING),  # a pending id where none belongs
        TerminalSpec("confirm", ID),
        TerminalSpec("confirm", ID, "pd-ABCDEFGH"),
        TerminalSpec("confirm", ID, "pd-abc"),
        TerminalSpec("reject", ID, "--yes"),
        TerminalSpec("reject", ID, "pd-abcdefgh\n"),
        TerminalSpec("nope", ID),
    ],
)
def test_a_value_of_another_grammar_builds_no_vector(spec: TerminalSpec) -> None:
    with pytest.raises(ValueError):
        actions.terminal_argv(spec, FORWARD)


def test_a_bad_actor_builds_no_vector() -> None:
    for actor in ("", "alex", "human:", "human:a b", "root:x"):
        with pytest.raises(ValueError):
            actions.terminal_argv(TerminalSpec("sync", ID), Forward(actor=actor))


def test_the_notice_names_the_command_and_the_tools() -> None:
    notice = actions.terminal_notice(TerminalSpec("sync", ID), FORWARD)
    assert notice.startswith("running `ticket-work ") and "sync -- jira:PROJ-1" in notice
    assert "in the terminal; contacts ticketctl" in notice
    stop = actions.terminal_notice(TerminalSpec("stop", ID), FORWARD)
    assert "agent-spawn, jobsctl, ticket-queue and ticketctl" in stop
    assert "the record's write" in actions.terminal_notice(specs()["confirm"], FORWARD)
    assert "\n" not in notice and "\x1b" not in notice


def test_the_result_line_is_built_from_the_exit_and_never_from_output() -> None:
    sync = TerminalSpec("sync", ID)
    assert actions.terminal_result_line(sync, TerminalOutcome(0)).startswith(
        "sync jira:PROJ-1 exited 0; contacted ticketctl"
    )
    assert "exited 13" in actions.terminal_result_line(sync, TerminalOutcome(13))
    assert "killed by signal 9" in actions.terminal_result_line(
        sync, TerminalOutcome(None, term_signal=9)
    )
    assert "could not be started" in actions.terminal_result_line(
        sync, TerminalOutcome(None, start_error="FileNotFoundError")
    )
    hostile = TerminalSpec("sync", "x\x1b[31m")  # an id outside the grammar never gets here, but
    assert "\x1b" not in actions.terminal_result_line(hostile, TerminalOutcome(0))
    assert len(actions.terminal_result_line(sync, TerminalOutcome(0))) <= actions.TEXT_CAP


# --- the keys of the model -----------------------------------------------------------------------


def pending_row(n: int, pending: list[Any], **kwargs: Any) -> dict[str, Any]:
    item = row(n, **kwargs)
    item["pending"] = pending
    return item


def state(items: list[dict[str, Any]], *, terminals: bool = True, forward: bool = True) -> Any:
    return model.State(
        items,
        now=NOW,
        forward=FORWARD if forward else None,
        terminals=terminals,
        mono=lambda: 1000.0,
    )


def test_every_key_of_stage_7_is_bound_and_available() -> None:
    assert keys.LAST_STAGE_IMPLEMENTED == 7
    assert all(binding.available for binding in keys.BINDINGS)
    for key in "sSucxX":
        binding = keys.binding_for(key)
        assert binding is not None and binding.stage == 7 and binding.available


@pytest.mark.parametrize(
    ("key", "kind"),
    [("s", "sync"), ("S", "restart"), ("u", "resume"), ("x", "stop")],
)
def test_a_key_runs_its_terminal_command_with_no_dialog_of_the_tui(key: str, kind: str) -> None:
    s = state([row(1)])
    effects = s.handle(key, SIZE)
    assert effects == [model.RunTerminal(TerminalSpec(kind, "jira:PROJ-1"))]
    assert s.dialog is None  # the command asks its own question, the TUI never answers it (BT-2)
    assert s.writing is None
    assert s.status.startswith("running `ticket-work ") and "in the terminal" in s.status


def test_c_runs_confirm_for_the_one_open_record_and_x_capital_runs_reject() -> None:
    s = state([pending_row(1, [PENDING])])
    assert s.handle("c", SIZE) == [model.RunTerminal(TerminalSpec("confirm", ID, PENDING))]
    assert s.handle("X", SIZE) == [model.RunTerminal(TerminalSpec("reject", ID, PENDING))]
    assert s.dialog is None


@pytest.mark.parametrize("key", ["c", "X"])
def test_c_and_x_capital_with_no_record_say_so_and_run_nothing(key: str) -> None:
    s = state([row(1)])
    assert s.handle(key, SIZE) == []
    assert "no open pending record" in s.status


def test_a_record_that_is_not_of_the_grammar_is_never_passed() -> None:
    s = state([pending_row(1, ["pd-ABCDEFGH", "--yes", 7, "pd-abc"])])
    assert s.handle("c", SIZE) == []
    assert "no open pending record" in s.status


@pytest.mark.parametrize(("key", "kind"), [("c", "confirm"), ("X", "reject")])
def test_several_records_open_a_picker_and_the_choice_runs_the_command(key: str, kind: str) -> None:
    records = ["pd-aaaaaaaa", "pd-bbbbbbbb", "pd-aaaaaaaa", "pd-cccccccc"]  # a repeat is dropped
    s = state([pending_row(1, records)])
    assert s.handle(key, SIZE) == []
    assert s.dialog is not None and s.dialog.kind == "pick" and s.dialog.purpose == kind
    assert s.dialog.choices == ["pd-aaaaaaaa", "pd-bbbbbbbb", "pd-cccccccc"]
    assert s.handle("9", SIZE) == []  # out of range
    assert s.handle("x", SIZE) == []  # not a choice
    effects = s.handle("2", SIZE)
    assert effects == [model.RunTerminal(TerminalSpec(kind, ID, "pd-bbbbbbbb"))]
    assert s.dialog is None


def test_escape_leaves_the_picker_and_runs_nothing() -> None:
    s = state([pending_row(1, ["pd-aaaaaaaa", "pd-bbbbbbbb"])])
    s.handle("c", SIZE)
    assert s.handle("escape", SIZE) == []
    assert s.dialog is None


def test_the_picker_shows_at_most_nine_records() -> None:
    records = [f"pd-{chr(97 + n)}aaaaaaa" for n in range(12)]
    s = state([pending_row(1, records)])
    s.handle("c", SIZE)
    assert s.dialog is not None and len(s.dialog.choices) == 9


def test_no_terminal_runner_means_no_terminal_command() -> None:
    s = state([row(1)], terminals=False)
    assert s.handle("s", SIZE) == []
    assert "no terminal command can run here" in s.status


def test_no_command_context_at_all_runs_nothing() -> None:
    s = state([row(1)], terminals=True, forward=False)
    for key in "sSucxX":
        assert s.handle(key, SIZE) == []
    assert "without a command runner" in s.status


def test_an_empty_list_and_an_id_outside_the_grammar_run_nothing() -> None:
    assert state([]).handle("s", SIZE) == []
    bad = row(1)
    bad["id"] = "has space"
    assert state([bad]).handle("s", SIZE) == []


@pytest.mark.parametrize("title", HOSTILE_TITLES)
def test_a_hostile_title_never_reaches_a_vector_or_the_notice(title: str) -> None:
    s = state([pending_row(1, [PENDING], title=title)])
    for key in "sSucxX":
        for effect in s.handle(key, SIZE):
            assert isinstance(effect, model.RunTerminal)
            blob = "\0".join(actions.terminal_argv(effect.spec, FORWARD))
            blob += actions.terminal_notice(effect.spec, FORWARD)
            assert "\x1b" not in blob and "[@click" not in blob and title not in blob or not title


def test_after_a_child_the_status_says_what_happened_and_the_list_is_read_again() -> None:
    s = state([row(1)])
    spec = TerminalSpec("sync", "jira:PROJ-1")
    effects = s.apply_terminal(spec, TerminalOutcome(2))
    assert effects == [model.ReadRows(after_write=True)]
    assert "exited 2" in s.status


def test_the_list_is_read_again_after_a_child_that_did_not_start_or_was_killed() -> None:
    spec = TerminalSpec("stop", "jira:PROJ-1")
    for outcome in (
        TerminalOutcome(None, start_error="FileNotFoundError"),
        TerminalOutcome(None, 9),
    ):
        s = state([row(1)])
        assert s.apply_terminal(spec, outcome) == [model.ReadRows(after_write=True)]


def test_after_a_signal_ended_the_child_nothing_is_read_and_the_status_is_left() -> None:
    s = state([row(1)])
    s.status = "x"
    spec = TerminalSpec("sync", "jira:PROJ-1")
    assert s.apply_terminal(spec, TerminalOutcome(None, interrupted=15)) == []
    assert s.status == "x"


def test_the_help_has_no_key_marked_not_in_this_version() -> None:
    s = state([row(1)])
    s.handle("?", SIZE)
    text = "\n".join(s.view((120, 60)))
    assert "not in this version" not in text and "sync the item" in text


# --- the runner ----------------------------------------------------------------------------------


class FakeTerminalGateway(Gateway):
    def __init__(self, answer: TerminalRun | Exception) -> None:
        super().__init__()
        self.answer = answer
        self.calls: list[dict[str, Any]] = []

    def run_self_terminal(  # type: ignore[override]
        self,
        args: Sequence[str],
        *,
        env: Mapping[str, str],
        label: str,
        notice: str,
        pending_signal: Callable[[], int | None],
    ) -> TerminalRun:
        self.calls.append({"args": list(args), "env": dict(env), "label": label, "notice": notice})
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def never() -> int | None:
    return None


def test_the_runner_passes_the_vector_label_notice_and_explicit_environment() -> None:
    fake = FakeTerminalGateway(TerminalRun(3, None, None, 77))
    env = {"PATH": "/x", "TERM": "xterm"}
    run = children.gateway_terminal_runner(fake, env)
    outcome = run(["--actor=human:a", "sync", "--", "j:K-1"], "sync", "NOTICE", never)
    call = fake.calls[0]
    assert call["args"] == ["--actor=human:a", "sync", "--", "j:K-1"]
    assert call["label"] == "sync" and call["notice"] == "NOTICE" and call["env"] == env
    assert outcome == TerminalOutcome(3, None, None)
    env["INJECTED"] = "1"
    run(["x"], "x", "n", never)
    assert "INJECTED" not in fake.calls[1]["env"]


def test_the_runner_reports_a_signal_death_and_an_interrupt() -> None:
    killed = children.gateway_terminal_runner(
        FakeTerminalGateway(TerminalRun(None, 9, None, 1)), {}
    )
    assert killed(["x"], "x", "n", never) == TerminalOutcome(None, 9, None)
    ended = children.gateway_terminal_runner(
        FakeTerminalGateway(TerminalRun(None, None, 15, 1)), {}
    )
    assert ended(["x"], "x", "n", never).interrupted == 15


@pytest.mark.parametrize(
    "failure",
    [
        FileNotFoundError("x"),
        PermissionError("x"),
        GatewayError("x"),
        OSError("x"),
        ValueError("x"),
    ],
)
def test_a_child_that_cannot_start_is_an_outcome_never_an_exception(failure: Exception) -> None:
    """The screen is suspended while the runner runs: an exception there would leave it so."""
    run = children.gateway_terminal_runner(FakeTerminalGateway(failure), {})
    outcome = run(["x"], "x", "n", never)
    assert outcome.start_error == type(failure).__name__ and outcome.exit_code is None


def test_the_terminal_entry_is_a_second_entry_and_the_captured_one_is_unchanged() -> None:
    """``run_self`` is the captured entry and ``run_self_terminal`` the terminal one; both build the
    same command for this tool, which a test can replace."""
    gateway = Gateway(self_command=["/bin/echo", "tool"])
    assert gateway.self_command == ("/bin/echo", "tool")
    assert Gateway().self_command[1:] == ("-P", "-m", "ticket_work")


def test_only_the_runner_starts_a_terminal_child() -> None:
    """B-1 and the boundary: the terminal entry is used by one module of ``browse`` and defined in
    the gateway (the captured entry has its own test in ``test_browse_children.py``), and the
    terminal handling (``tcsetpgrp``, ``termios``) is nowhere else in ``src``."""
    from pathlib import Path

    src = Path(__file__).resolve().parent.parent / "src" / "ticket_work"
    users = sorted(
        str(path.relative_to(src))
        for path in src.rglob("*.py")
        if "run_self_terminal" in path.read_text(encoding="utf-8")
    )
    assert users == ["browse/children.py", "gateway.py"]
    handling = sorted(
        str(path.relative_to(src))
        for path in src.rglob("*.py")
        if "tcsetpgrp" in path.read_text(encoding="utf-8")
    )
    assert handling == ["gateway.py"]
