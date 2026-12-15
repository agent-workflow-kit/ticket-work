"""The captured actions in the view model (no Textual, no process): the dialog flow of A-2, the
text boxes, the picker, the early ``y``, the quit refusal while a write runs and the effects. A fake
clock stands in for the monotonic one. Runs with and without the extra."""

from __future__ import annotations

from typing import Any

import pytest

from tests.test_browse_actions import (
    LINK_PLAN,
    PRUNE_PLAN,
    REF,
    SYNC_PLAN,
    UNLINK_PLAN,
    done,
    error,
)
from tests.test_browse_model import HOSTILE_TITLES, NOW, row
from ticket_work.browse import actions, keys, model
from ticket_work.browse.actions import Forward, Outcome, Spec
from ticket_work.browse.model import CancelAction, Quit, ReadRows, RunAction, State

SIZE = (100, 30)
ID = "jira:PROJ-1"
FORWARD = Forward(actor="human:alex")


class Clock:
    def __init__(self) -> None:
        self.now = 500.0

    def __call__(self) -> float:
        return self.now


def make(*items: dict[str, Any], forward: Forward | None = FORWARD) -> tuple[State, Clock]:
    clock = Clock()
    state = State(list(items or [row(1)]), now=NOW, forward=forward, mono=clock)
    return state, clock


def press(state: State, *names: str) -> list[model.Effect]:
    out: list[model.Effect] = []
    for name in names:
        out += state.handle(name, SIZE)
    return out


def type_text(state: State, text: str) -> None:
    for ch in text:
        state.handle("space" if ch == " " else ch, SIZE)


def only_run(effects: list[model.Effect]) -> RunAction:
    runs = [e for e in effects if isinstance(e, RunAction)]
    assert len(runs) == 1, effects
    return runs[0]


def text_of(state: State) -> str:
    return "\n".join(state.view(SIZE))


def answer(state: State, run: RunAction, outcome: Outcome) -> list[model.Effect]:
    return state.apply_action(run.token, outcome)


def confirm(state: State, clock: Clock) -> list[model.Effect]:
    clock.now += 1.0  # past the 300 ms rule
    return state.handle("y", SIZE)


# --- the keys -----------------------------------------------------------------------------------


def test_the_stage_6_keys_are_available_and_the_terminal_keys_are_not() -> None:
    assert keys.LAST_STAGE_IMPLEMENTED >= 6
    for name in "lLPUd":
        binding = keys.binding_for(name)
        assert binding is not None and binding.available, name
    for name in "sSucxX":
        binding = keys.binding_for(name)
        assert binding is not None and not binding.available, name
    state, _ = make()
    assert press(state, "s") == [] and "not available" in state.status


def test_without_a_forward_no_action_runs() -> None:
    state, _ = make(forward=None)
    for key in "lLPUd":
        assert press(state, key) == []
        assert state.dialog is None and state.status
    assert state.writing is None


def test_with_nothing_selected_no_action_opens() -> None:
    state = State([], now=NOW, forward=FORWARD)
    for key in "lLPUd":
        assert state.handle(key, SIZE) == [] and state.dialog is None and state.status


def test_a_row_with_an_id_a_command_cannot_take_runs_nothing() -> None:
    bad = row(1)
    bad["id"] = "jira:A B"
    state, _ = make(bad)
    for key in "lLPUd":
        assert press(state, key) == [] and state.dialog is None
        assert "id" in state.status


# --- dry run first, then the command (P) --------------------------------------------------------


def test_prune_runs_a_dry_run_first_then_the_write_after_y() -> None:
    state, clock = make(row(1, title="finished", phase="merged"))
    effects = press(state, "P")
    dry = only_run(effects)
    assert dry.spec == Spec("prune", ID, dry_run=True) and not dry.spec.writes
    assert state.dialog is not None and state.dialog.kind == "check"
    assert state.writing is None and "checking" in text_of(state)
    # nothing but escape and n do anything while the dry run is out
    assert press(state, "y") == [] and state.dialog.kind == "check"

    clock.now += 0.0
    assert answer(state, dry, done(0, PRUNE_PLAN)) == []
    assert state.dialog is not None and state.dialog.kind == "confirm"
    shown = text_of(state)
    assert "jira:PROJ-1" in shown and "merged" in shown and "finished" in shown
    assert "y runs it" in shown and "no other tool" in shown

    run = only_run(confirm(state, clock))
    assert run.spec == Spec("prune", ID) and run.spec.writes
    assert state.writing == run.spec and state.dialog is not None and state.dialog.kind == "run"
    assert run.token != dry.token

    effects = answer(state, run, done(0, {**PRUNE_PLAN, "dry_run": False}))
    assert effects == [ReadRows(after_write=True)]  # the list is read again, never patched
    assert state.dialog is None and state.writing is None
    assert "pruned" in state.status


def test_a_y_within_300_ms_of_the_dialog_opening_is_dropped() -> None:
    state, clock = make()
    dry = only_run(press(state, "P"))
    answer(state, dry, done(0, PRUNE_PLAN))
    opened = clock.now
    for gap in (0.0, 0.1, 0.299):
        clock.now = opened + gap
        assert state.handle("y", SIZE) == [] and state.writing is None
        assert state.dialog is not None and state.dialog.kind == "confirm"
        assert "too soon" in state.dialog.note
    clock.now = opened + 0.3
    assert only_run(state.handle("y", SIZE)).spec.writes


def test_the_300_ms_run_from_when_the_dialog_opened_not_from_the_key() -> None:
    state, clock = make()
    dry = only_run(press(state, "P"))
    clock.now += 50.0  # the dry run was slow
    answer(state, dry, done(0, PRUNE_PLAN))
    assert state.handle("y", SIZE) == []  # the dialog has just opened


def test_a_refusal_shows_the_reason_and_has_no_y() -> None:
    state, clock = make()
    dry = only_run(press(state, "P"))
    answer(state, dry, done(20, error("not_active", "the item is not finished")))
    assert state.dialog is not None and state.dialog.kind == "refused"
    shown = text_of(state)
    assert "not_active" in shown and "the item is not finished" in shown
    assert "y runs" not in shown
    clock.now += 5.0
    assert press(state, "y") == [] and state.writing is None  # y does nothing
    assert state.dialog is not None
    assert press(state, "escape") == [] and state.dialog is None


@pytest.mark.parametrize("closer", ["n", "escape"])
def test_n_and_escape_cancel_a_plan_and_nothing_is_written(closer: str) -> None:
    state, clock = make()
    dry = only_run(press(state, "P"))
    answer(state, dry, done(0, PRUNE_PLAN))
    clock.now += 5.0
    assert press(state, closer) == [] and state.dialog is None and state.writing is None


@pytest.mark.parametrize("stray", ["q", "j", "x", "a", "enter", "space", "Y", "?", "/", "F", "r"])
def test_no_other_key_does_anything_in_a_dialog(stray: str) -> None:
    state, clock = make()
    dry = only_run(press(state, "P"))
    answer(state, dry, done(0, PRUNE_PLAN))
    clock.now += 5.0
    before = (state.index, state.pane_open, state.all_items, state.help_open)
    assert press(state, stray) == []
    assert state.dialog is not None and state.dialog.kind == "confirm" and state.writing is None
    assert (state.index, state.pane_open, state.all_items, state.help_open) == before


def test_abandoning_a_dry_run_cancels_it_and_drops_its_late_answer() -> None:
    state, clock = make()
    dry = only_run(press(state, "P"))
    assert press(state, "escape") == [CancelAction(dry.token)]
    assert state.dialog is None
    assert answer(state, dry, done(0, PRUNE_PLAN)) == [] and state.dialog is None
    clock.now += 5.0
    assert press(state, "y") == []  # nothing to confirm


def test_a_late_answer_for_an_older_action_does_not_touch_a_newer_dialog() -> None:
    state, _ = make()
    first = only_run(press(state, "P"))
    press(state, "escape")
    second = only_run(press(state, "d"))
    answer(state, first, done(0, PRUNE_PLAN))
    assert state.dialog is not None and state.dialog.kind == "check"
    answer(state, second, done(0, SYNC_PLAN))
    assert state.dialog is not None and state.dialog.kind == "info"


def test_a_runner_that_failed_is_a_refusal_not_a_crash() -> None:
    state, _ = make()
    dry = only_run(press(state, "P"))
    state.apply_action(dry.token, None, "internal")
    assert state.dialog is not None and state.dialog.kind == "refused"
    assert "could not be started" in text_of(state)


# --- quit is refused while a write runs ---------------------------------------------------------


@pytest.mark.parametrize("quitter", ["q", "ctrl+q", "ctrl+c"])
def test_quit_is_refused_while_a_write_runs_and_allowed_after(quitter: str) -> None:
    state, clock = make()
    dry = only_run(press(state, "P"))
    answer(state, dry, done(0, PRUNE_PLAN))
    run = only_run(confirm(state, clock))
    assert state.handle(quitter, SIZE) == []
    assert "write is running" in text_of(state) or "write is running" in state.status
    assert state.handle(quitter, (10, 3)) == []  # also on a screen that is too small
    answer(state, run, done(0, {"dry_run": False}))
    assert state.handle(quitter, SIZE) == [Quit("back", ())]


@pytest.mark.parametrize("quitter", ["ctrl+q", "ctrl+c"])
def test_a_dry_run_or_a_dialog_can_be_abandoned_by_quitting(quitter: str) -> None:
    state, _ = make()
    press(state, "P")
    assert state.handle(quitter, SIZE) == [Quit("back", ())]


def test_a_second_write_cannot_start_while_one_runs() -> None:
    state, clock = make()
    dry = only_run(press(state, "P"))
    answer(state, dry, done(0, PRUNE_PLAN))
    confirm(state, clock)
    assert press(state, "P", "l", "U", "d", "L") == []
    assert state.dialog is not None and state.dialog.kind == "run"


def test_a_write_that_failed_to_start_still_reads_the_list_again() -> None:
    state, clock = make()
    dry = only_run(press(state, "P"))
    answer(state, dry, done(0, PRUNE_PLAN))
    run = only_run(confirm(state, clock))
    effects = answer(state, run, Outcome(None, "", "", timed_out=True))
    assert (
        effects == [ReadRows(after_write=True)]
        and "timed out" in state.status
        and state.writing is None
    )


@pytest.mark.parametrize(
    ("outcome", "shown"),
    [
        (done(13, error(None)), "waiting for confirmation: c on this item"),
        (done(20, error("live", "the agent is live")), "refused (live)"),
        (done(20, error("busy", "lease")), "refused (busy)"),
        (done(1, "", "boom"), "exited 1: boom"),
    ],
)
def test_exit_13_and_20_and_others_show_as_stated(outcome: Outcome, shown: str) -> None:
    state, clock = make()
    answer(state, only_run(press(state, "P")), done(0, PRUNE_PLAN))
    run = only_run(confirm(state, clock))
    answer(state, run, outcome)
    assert shown in state.status and state.dialog is None


# --- link (l) -----------------------------------------------------------------------------------


def test_l_opens_a_text_box_checks_the_grammar_then_dry_runs() -> None:
    state, clock = make()
    assert press(state, "l") == [] and state.dialog is not None and state.dialog.kind == "box"
    type_text(state, "not a ref")
    assert press(state, "enter") == [] and state.dialog.kind == "box"
    assert "not a pull request" in state.dialog.note
    state.handle("ctrl+u", SIZE)
    type_text(state, "https://git.example.com/group/proj/pull/12")
    dry = only_run(press(state, "enter"))
    assert dry.spec == Spec("link", ID, REF, dry_run=True)
    assert state.dialog is not None and state.dialog.kind == "check"
    answer(state, dry, done(0, LINK_PLAN))
    assert "forgectl" in text_of(state) and REF in text_of(state)
    run = only_run(confirm(state, clock))
    assert run.spec == Spec("link", ID, REF)
    answer(state, run, done(0, {**LINK_PLAN, "dry_run": False}))
    assert "linked" in state.status


def test_l_text_box_edits_like_the_other_lines() -> None:
    state, _ = make()
    press(state, "l")
    type_text(state, "ab")
    state.handle("backspace", SIZE)
    assert state.dialog is not None and state.dialog.line is not None
    assert state.dialog.line.text == "a"
    state.handle("ctrl+u", SIZE)
    assert state.dialog.line.text == ""
    assert state.paste("host/x#1\n\x1b[2J rest") == []
    assert "\n" not in state.dialog.line.text and "\x1b" not in state.dialog.line.text
    press(state, "escape")
    assert state.dialog is None


def test_l_box_is_bounded() -> None:
    state, _ = make()
    press(state, "l")
    type_text(state, "x" * 5000)
    assert state.dialog is not None and state.dialog.line is not None
    assert len(state.dialog.line.text) <= actions.MAX_REF_CHARS
    assert press(state, "enter") == [] and state.dialog.kind == "box"


@pytest.mark.parametrize("title", HOSTILE_TITLES)
def test_a_hostile_title_is_drawn_plain_and_never_in_a_vector(title: str) -> None:
    state, clock = make(row(1, title=title, phase="merged"))
    effects: list[model.Effect] = []
    effects += press(state, "P")
    dry = only_run(effects)
    answer(state, dry, done(0, PRUNE_PLAN))
    drawn = text_of(state)
    assert "\x1b" not in drawn and "\x07" not in drawn and "‮" not in drawn
    assert all(len(line) < 400 for line in state.view(SIZE))
    run = only_run(confirm(state, clock))
    for spec in (dry.spec, run.spec):
        text = "\x00".join(actions.argv(spec, FORWARD))
        if title.strip():
            assert title not in text
        assert spec.answer is None


# --- unlink (L) ---------------------------------------------------------------------------------


def links(*refs: str) -> list[dict[str, Any]]:
    return [{"pr": r, "pr_state": "open", "draft": False, "counts": True} for r in refs]


def test_L_with_no_links_says_so_and_runs_nothing() -> None:
    state, _ = make()
    assert press(state, "L") == [] and state.dialog is None
    assert "no linked pull request" in state.status


def test_L_picks_a_link_then_dry_runs_then_asks() -> None:
    a, b = "git.example.com/group/proj#12", "git.example.com/group/proj#13"
    state, clock = make(row(1, prs=links(a, b)))
    press(state, "L")
    assert state.dialog is not None and state.dialog.kind == "pick"
    shown = text_of(state)
    assert a in shown and b in shown
    assert press(state, "3") == [] and state.dialog.kind == "pick"  # out of range
    assert press(state, "x") == []
    dry = only_run(press(state, "2"))
    assert dry.spec == Spec("unlink", ID, b, dry_run=True)
    answer(state, dry, done(0, UNLINK_PLAN))
    assert f"unlink -- {ID} {b}" in "\n".join(state.dialog.lines)
    run = only_run(confirm(state, clock))
    assert run.spec == Spec("unlink", ID, b)


def test_L_skips_a_link_whose_reference_is_not_of_the_grammar_and_caps_the_list() -> None:
    good = [f"git.example.com/group/proj#{n}" for n in range(1, 15)]
    state, _ = make(row(1, prs=links("not a ref", "-x/p#1", *good)))
    press(state, "L")
    assert state.dialog is not None and len(state.dialog.choices) == 9
    assert state.dialog.choices == good[:9]


def test_L_escape_closes_the_picker() -> None:
    state, _ = make(row(1, prs=links("git.example.com/g/p#1")))
    press(state, "L", "escape")
    assert state.dialog is None


# --- resume with an answer (U) ------------------------------------------------------------------


def test_U_has_no_dry_run_and_runs_after_the_answer_and_its_own_y() -> None:
    state, clock = make()
    assert press(state, "U") == [] and state.dialog is not None and state.dialog.kind == "box"
    assert press(state, "enter") == [] and state.dialog.kind == "box"  # blank: refused
    assert "empty" in state.dialog.note
    type_text(state, "take the second plan")
    assert press(state, "enter") == []  # no child yet: there is no dry run
    assert state.dialog is not None and state.dialog.kind == "confirm"
    shown = text_of(state)
    assert "take the second plan" in shown and "agent-spawn" in shown and "jobsctl" in shown
    assert state.writing is None
    clock.now += 1.0
    run = only_run(state.handle("y", SIZE))
    assert run.spec == Spec("resume", ID, answer="take the second plan")
    assert run.spec.writes and run.spec.stdin == "take the second plan"
    assert not any(isinstance(e, RunAction) for e in answer(state, run, done(0, {})))
    assert "resumed" in state.status


def test_U_early_y_is_dropped_and_n_cancels() -> None:
    state, clock = make()
    press(state, "U")
    type_text(state, "go")
    press(state, "enter")
    assert state.handle("y", SIZE) == []  # the confirmation has just opened
    assert state.writing is None
    clock.now += 1.0
    assert press(state, "n") == [] and state.dialog is None and state.writing is None


def test_U_answer_with_a_hostile_text_stays_off_argv_and_is_drawn_plain() -> None:
    state, clock = make()
    press(state, "U")
    state.paste("a\x00b \x1b]52;c;ZXZpbA==\x07 [@click=app.quit]x[/] ‮ end\nsecond")
    assert state.dialog is not None and state.dialog.line is not None
    typed = state.dialog.line.text
    assert "\x00" not in typed and "\x1b" not in typed and "\n" not in typed
    press(state, "enter")
    drawn = text_of(state)
    assert "\x1b" not in drawn and "‮" not in drawn
    run = only_run(confirm(state, clock))
    words = actions.argv(run.spec, FORWARD)
    assert typed not in "\x00".join(words) and run.spec.answer == typed
    assert "end second" in typed  # the newline became one space


def test_U_text_is_checked_by_the_tui_before_it_runs() -> None:
    state, _ = make()
    press(state, "U")
    type_text(state, " ")
    assert press(state, "enter") == [] and state.dialog is not None and state.dialog.kind == "box"


# --- the preview (d) ----------------------------------------------------------------------------


def test_d_is_a_captured_dry_run_sync_with_an_informational_dialog() -> None:
    state, clock = make()
    run = only_run(press(state, "d"))
    assert run.spec == Spec("preview", ID, dry_run=True) and not run.spec.writes
    assert state.writing is None and state.dialog is not None and state.dialog.kind == "check"
    answer(state, run, done(0, SYNC_PLAN))
    assert state.dialog is not None and state.dialog.kind == "info"
    assert "pr_opened" in text_of(state) and "y runs" not in text_of(state)
    clock.now += 5.0
    assert press(state, "y") == []
    assert press(state, "escape") == [] and state.dialog is None  # nothing was written: no re-read


def test_a_refused_preview_shows_the_reason() -> None:
    state, _ = make()
    run = only_run(press(state, "d"))
    answer(state, run, done(12, error(None, "ticketctl is down", "lower_failed")))
    assert state.dialog is not None and state.dialog.kind == "refused"
    assert "lower_failed" in text_of(state)


# --- the screen ---------------------------------------------------------------------------------


def test_every_dialog_state_draws_at_every_size_without_raising() -> None:
    sizes = [(w, h) for w in (1, 10, 39, 40, 41, 79, 100, 200) for h in (1, 9, 10, 11, 24, 60)]
    for width, height in sizes:
        for flow in ("box", "check", "confirm", "refused", "info", "pick", "run"):
            state, clock = make(row(1, prs=links("git.example.com/g/p#1")))
            clock.now = 500.0
            state.handle("j", (100, 30))
            if flow == "box":
                state.handle("l", (100, 30))
            elif flow == "pick":
                state.handle("L", (100, 30))
            else:
                key = "d" if flow == "info" else "P"
                run = only_run(state.handle(key, (100, 30)))
                if flow != "check":
                    plan = SYNC_PLAN if flow == "info" else PRUNE_PLAN
                    outcome = done(20, error("not_active")) if flow == "refused" else done(0, plan)
                    state.apply_action(run.token, outcome)
                if flow == "run":
                    clock.now += 1.0
                    state.handle("y", (100, 30))
            lines = state.view((width, height))
            assert all(model.cells.cell_len(line) <= width for line in lines)
            assert len(lines) <= height


# --- review fixes ---------------------------------------------------------------------------------


def test_a_pasted_newline_cr_and_tab_become_one_space_each_run() -> None:
    state, _ = make()
    press(state, "U")
    state.paste("a\nb\r\nc\td\n\ne")
    assert state.dialog is not None and state.dialog.line is not None
    assert state.dialog.line.text == "a b c d e"


@pytest.mark.parametrize("key", ["l", "L"])
@pytest.mark.parametrize("work_id", ["-x", "--yes", "a.b", "jira:PROJ"])
def test_link_and_unlink_refuse_a_work_id_that_is_not_a_ticket_key(key: str, work_id: str) -> None:
    item = row(1, prs=links("git.example.com/g/p#1"))
    item["id"] = work_id
    state, _ = make(item)
    assert press(state, key) == [] and state.dialog is None
    assert "ticket key" in state.status


def test_the_other_actions_still_take_a_work_id_that_is_not_a_ticket_key() -> None:
    item = row(1)
    item["id"] = "-x"
    state, _ = make(item)
    assert only_run(press(state, "P")).spec == Spec("prune", "-x", dry_run=True)


def test_the_picker_lists_a_pull_request_once() -> None:
    a, b = "git.example.com/group/proj#12", "git.example.com/group/proj#13"
    state, _ = make(row(1, prs=links(a, b, a, b, a)))
    press(state, "L")
    assert state.dialog is not None and state.dialog.choices == [a, b]


def prune_dialog(state: State, clock: Clock, warnings: int) -> None:
    plan = {
        **PRUNE_PLAN,
        "warnings": [
            {"code": "agent_left", "message": f"agent a{n} was left", "board": None, "tool": None}
            for n in range(warnings)
        ],
    }
    answer(state, only_run(press(state, "P")), done(0, plan))
    assert state.dialog is not None and state.dialog.kind == "confirm"


@pytest.mark.parametrize("size", [(40, 10), (80, 24), (60, 12)])
def test_a_long_plan_is_clipped_but_the_command_contacts_and_hint_stay(
    size: tuple[int, int],
) -> None:
    state, clock = make()
    prune_dialog(state, clock, 20)
    lines = state.view(size)
    text = "\n".join(lines)
    assert "ticket-work" in text and "contacts:" in text and "y runs it" in text, text
    assert "... " in text and " more" in text, text
    assert len(lines) == size[1] and all(model.cells.cell_len(x) <= size[0] for x in lines)


def test_a_long_command_gives_way_before_the_plan_does() -> None:
    forward = Forward(
        actor="human:alex",
        config_path="/home/user/.config/ticket-work/" + "d" * 70 + "/config.toml",
        decision_ids=("d1", "d2"),
    )
    state, clock = make(forward=forward)
    prune_dialog(state, clock, 20)
    lines = state.view((40, 10))
    text = "\n".join(lines)
    assert "warning agent_left" in text or " more" in text, text
    assert "contacts:" in text, text
    assert text.count("y runs it") == 1, text
    assert len(lines) == 10 and all(model.cells.cell_len(x) <= 40 for x in lines)


def test_a_short_plan_is_shown_whole_without_a_more_line() -> None:
    state, clock = make()
    prune_dialog(state, clock, 2)
    text = "\n".join(state.view((80, 24)))
    assert "more" not in text and text.count("warning agent_left") == 2


def test_the_confirm_dialog_of_u_keeps_contacts_and_the_hint_at_a_small_size() -> None:
    state, _ = make()
    press(state, "U")
    type_text(state, "x " * 400)
    press(state, "enter")
    text = "\n".join(state.view((40, 10)))
    assert "contacts:" in text and "sends it" in text
