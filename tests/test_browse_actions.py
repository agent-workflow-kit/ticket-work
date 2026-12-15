"""The argument vectors, the checks and the dialogs of the captured actions of ``browse`` (no
Textual, no process): goldens per action, the closed command set, the untrusted-text rules and the
dialog built from a dry run's own answer. Runs with and without the extra."""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests.helpers import assert_golden, validate_against
from tests.test_browse_model import HOSTILE_TITLES, row
from ticket_work import cli
from ticket_work.browse import actions
from ticket_work.browse.actions import Forward, Outcome, Spec

ACTOR = "human:alex"
FORWARD = Forward(actor=ACTOR)
ID = "jira:PROJ-1"
REF = "git.example.com/group/proj#12"


def specs() -> dict[str, Spec]:
    return {
        "link dry": Spec("link", ID, REF, dry_run=True),
        "link": Spec("link", ID, REF),
        "unlink dry": Spec("unlink", ID, REF, dry_run=True),
        "unlink": Spec("unlink", ID, REF),
        "prune dry": Spec("prune", ID, dry_run=True),
        "prune": Spec("prune", ID),
        "resume answer": Spec("resume", ID, answer="use the second plan"),
        "preview": Spec("preview", ID, dry_run=True),
    }


def test_argv_goldens() -> None:
    lines = []
    for name, spec in specs().items():
        lines.append(f"{name}: {json.dumps(actions.argv(spec, FORWARD))}")
    full = Forward(
        actor="human:me", config_path="/etc/tw.yaml", decision_ids=("d1", "d2"), verbose=True
    )
    lines.append(f"forwarded: {json.dumps(actions.argv(Spec('prune', ID), full))}")
    quiet = Forward(actor="human:me", quiet=True)
    lines.append(f"quiet: {json.dumps(actions.argv(Spec('link', ID, REF, dry_run=True), quiet))}")
    for hostile in (
        "-x",
        "--yes",
    ):  # a leading - is a legal work id: it stays after -- or in --item=
        for name, spec in specs().items():
            same = Spec(spec.kind, hostile, spec.arg, spec.dry_run, spec.answer)
            lines.append(f"{hostile} {name}: {json.dumps(actions.argv(same, FORWARD))}")
    assert_golden("browse_actions_argv.txt", "\n".join(lines) + "\n")


@pytest.mark.parametrize("name", list(specs()))
def test_every_argv_parses_with_the_real_parser_into_the_documented_command(name: str) -> None:
    spec = specs()[name]
    parsed = cli.build_parser().parse_args(actions.argv(spec, FORWARD))
    assert parsed.command == spec.command
    assert parsed.actor == ACTOR and parsed.json is True
    assert parsed.dry_run is spec.dry_run
    assert parsed.yes is False  # no confirmation is ever passed
    if spec.command in ("link", "unlink"):
        assert (parsed.key, parsed.pr) == (ID, REF)
    elif spec.command == "prune":
        assert parsed.item == ID
    else:
        assert parsed.key == ID
    if spec.command == "resume":
        assert parsed.prompt_file == "-" and parsed.mode is None
    else:
        assert getattr(parsed, "prompt_file", None) is None


def test_no_yes_and_no_override_in_any_argv() -> None:
    for spec in specs().values():
        words = actions.argv(spec, Forward(actor=ACTOR, decision_ids=("d1",)))
        assert "--yes" not in words and "-y" not in words
        assert not any("override" in w for w in words)
        assert "--mode" not in " ".join(words)  # U passes no mode (A-2)


def test_the_actor_is_on_every_child_and_the_flags_come_before_the_command() -> None:
    for spec in specs().values():
        words = actions.argv(spec, FORWARD)
        assert f"--actor={ACTOR}" in words
        assert words.index(f"--actor={ACTOR}") < words.index(spec.command)
        assert "--json" in words


def test_the_dry_run_flag_is_present_exactly_for_dry_specs() -> None:
    for spec in specs().values():
        assert ("--dry-run" in actions.argv(spec, FORWARD)) is spec.dry_run


def test_the_command_set_is_closed() -> None:
    assert set(actions.ALLOWED_COMMANDS) == {
        "start",
        "resume",
        "sync",
        "stop",
        "confirm",
        "reject",
        "link",
        "unlink",
        "prune",
    }
    for forbidden in ("_job", "cron", "export", "validate", "list", "show", "browse", "pending"):
        assert forbidden not in actions.ALLOWED_COMMANDS
    assert set(actions.CAPTURED_COMMANDS) <= set(actions.ALLOWED_COMMANDS)
    assert set(actions.CAPTURED_COMMANDS) == {"resume", "sync", "link", "unlink", "prune"}
    for spec in specs().values():
        assert spec.command in actions.CAPTURED_COMMANDS


def test_a_command_outside_the_set_cannot_be_built() -> None:
    class Bad(Spec):
        @property
        def command(self) -> str:  # a spec that names a command the TUI never runs
            return "cron"

    with pytest.raises(ValueError, match="not a command"):
        actions.argv(Bad("link", ID, REF), FORWARD)
    with pytest.raises(ValueError):
        actions.argv(Spec("shell", ID), FORWARD)  # an unknown kind


@pytest.mark.parametrize(
    "work_id",
    ["", "jira:A B", "jira:A\nB", "a/b", "x" * 129, "é:K-1", "jira:K-1;ls", "$(id)"],
)
def test_a_bad_work_id_never_reaches_argv(work_id: str) -> None:
    assert not actions.work_id_ok(work_id)
    with pytest.raises(ValueError):
        actions.argv(Spec("prune", work_id), FORWARD)


@pytest.mark.parametrize(
    "work_id", ["jira:PROJ-1", "s:K-2", "a", "x" * 128, "a.b_c:D-10", "-x", "--yes", "-"]
)
def test_a_work_id_of_the_grammar_is_accepted(work_id: str) -> None:
    assert actions.work_id_ok(work_id)


@pytest.mark.parametrize("hostile", ["-x", "--yes", "-", "--"])
@pytest.mark.parametrize("name", list(specs()))
def test_a_work_id_with_a_leading_dash_is_never_read_as_a_flag(name: str, hostile: str) -> None:
    spec = specs()[name]
    words = actions.argv(Spec(spec.kind, hostile, spec.arg, spec.dry_run, spec.answer), FORWARD)
    if spec.kind == "prune":
        assert f"--item={hostile}" in words
    else:
        assert words[words.index("--") + 1] == hostile  # after the end of options
    parsed = cli.build_parser().parse_args(words)
    assert parsed.yes is False
    assert (parsed.item if spec.kind == "prune" else parsed.key) == hostile


def test_a_bad_actor_is_refused_not_passed() -> None:
    for actor in ("", "bob", "human:", "human:a b", "--yes", "auto:x\n", "human:" + "a" * 65):
        with pytest.raises(ValueError):
            actions.argv(Spec("prune", ID), Forward(actor=actor))


# --- the pull request reference of `l` -----------------------------------------------------------


@pytest.mark.parametrize(
    ("typed", "normal"),
    [
        ("git.example.com/group/proj#12", "git.example.com/group/proj#12"),
        ("https://git.example.com/group/proj/pull/12", "git.example.com/group/proj#12"),
        ("https://Git.Example.com/g/sub/proj/-/merge_requests/007", "git.example.com/g/sub/proj#7"),
        ("  git.example.com/g/p#3  ", "git.example.com/g/p#3"),
    ],
)
def test_a_typed_reference_is_normalized_by_the_commands_grammar(typed: str, normal: str) -> None:
    assert actions.check_pr(typed) == (normal, None)


@pytest.mark.parametrize(
    "typed",
    [
        "",
        "   ",
        "-x",
        "--yes",
        "-h/p#1",
        "12",
        "#12",
        "host/proj",
        "host/proj#0x1",
        "git.example.com/g/p#1\n",
        "git.example.com/g/p#1\x00",
        "git.example.com/g/p#1 --yes",
        "https://u:p@git.example.com/g/p/pull/1",
        "https://git.example.com/../p/pull/1",
        "‮git.example.com/g/p#1",
        "git.example.com/g/p#1" + "x" * 600,
        "git.example.com/" + "a/" * 300 + "p#1",
    ],
)
def test_a_bad_reference_is_refused_with_a_reason(typed: str) -> None:
    ref, problem = actions.check_pr(typed)
    assert ref is None and problem


# --- the answer of `U` ---------------------------------------------------------------------------


def test_a_good_answer_is_kept_as_typed() -> None:
    assert actions.check_answer("use the second plan é中") is None
    assert actions.check_answer("x" * actions.MAX_ANSWER_BYTES) is None


@pytest.mark.parametrize(
    "text",
    ["", "   ", "\t\n", "has\x00nul", "x" * (actions.MAX_ANSWER_BYTES + 1), "é" * 40000, "\ud800"],
)
def test_a_bad_answer_is_refused(text: str) -> None:
    assert actions.check_answer(text)


# --- the tools each command contacts --------------------------------------------------------------


def test_every_captured_action_names_its_tools() -> None:
    for spec in specs().values():
        assert actions.contacted(spec)  # a non-empty sentence, also for a local-only command
    assert "forgectl" in actions.contacted(Spec("link", ID, REF))
    assert "agent-spawn" in actions.contacted(Spec("resume", ID, answer="x"))
    assert "jobsctl" in actions.contacted(Spec("resume", ID, answer="x"))
    assert "ticket-queue" in actions.contacted(Spec("preview", ID, dry_run=True))
    assert "no other tool" in actions.contacted(Spec("prune", ID))


# --- the hostile title ----------------------------------------------------------------------------


@pytest.mark.parametrize("title", HOSTILE_TITLES)
def test_a_hostile_title_is_not_in_any_argv(title: str) -> None:
    item = row(1, title=title)
    assert item["title"] == title
    for spec in specs().values():
        text = "\x00".join(actions.argv(spec, FORWARD))
        if title.strip():
            assert title not in text
        assert "\x1b" not in text and "[@click" not in text


# --- outcomes -------------------------------------------------------------------------------------


def done(code: int, body: Any = None, err: str = "", **extra: Any) -> Outcome:
    text = body if isinstance(body, str) else ("" if body is None else json.dumps(body))
    return Outcome(code, text, err, **extra)


def error(reason: str | None, message: str = "refused", code: str = "refused") -> dict[str, Any]:
    return cli.error_envelope(code, message, reason=reason, details={})


LINK_PLAN: dict[str, Any] = {
    "work": ID,
    "link": {
        "pr_id": "p1",
        "repo_id": "r1",
        "pr": REF,
        "repo": "group/proj",
        "tier": "manual",
        "state": "linked",
        "counts": True,
        "label_synced": False,
        "facts": None,
        "linked_at": "2026-12-14T11:00:00Z",
    },
    "changed": True,
    "promoted": False,
    "applied": [],
    "dry_run": True,
}
UNLINK_PLAN = {"work": ID, "pr_id": "p1", "changed": True, "ignored": True, "dry_run": True}
PRUNE_PLAN: dict[str, Any] = {
    "dry_run": True,
    "removed": {"work_items": 1, "links": 2, "pending_resolved": 0, "pending_expired": 0},
    "skipped": 0,
    "warnings": [
        {"code": "agent_left", "message": "agent a1 was left", "board": None, "tool": None}
    ],
}
SYNC_PLAN = {
    "items": [
        {
            "id": ID,
            "phase": "working",
            "events": [],
            "would_events": ["pr_opened", "pr_merged"],
            "applied": [],
            "pending": [],
            "errors": [],
            "lease_held": False,
        }
    ],
    "claims_released": 0,
    "already_running": False,
    "rerun": False,
    "partial": False,
    "dry_run": True,
    "errors": [],
}


def test_the_sample_plans_are_valid_for_the_published_schemas() -> None:
    validate_against("cli/link.json", LINK_PLAN)
    validate_against("cli/unlink.json", UNLINK_PLAN)
    validate_against("cli/prune.json", PRUNE_PLAN)
    validate_against("cli/sync.json", SYNC_PLAN)
    validate_against("cli/error.json", error("not_active"))


SUBJECT = "jira:PROJ-1 [working] a title"


@pytest.mark.parametrize(
    ("name", "plan", "expected"),
    [
        ("link dry", LINK_PLAN, [REF, "manual", "group/proj"]),
        ("unlink dry", UNLINK_PLAN, ["p1", "ignored"]),
        ("prune dry", PRUNE_PLAN, ["1 work item", "2 links", "agent_left"]),
    ],
)
def test_a_good_dry_run_makes_a_dialog_with_y(name: str, plan: Any, expected: list[str]) -> None:
    dialog = actions.dialog_for(specs()[name], SUBJECT, done(0, plan))
    assert dialog.kind == "confirm" and dialog.run is not None
    assert dialog.run == specs()[name.removesuffix(" dry")]  # the same command, no dry run
    assert not dialog.run.dry_run
    text = "\n".join(dialog.lines)
    assert SUBJECT in text and "ticket-work" in text
    for word in expected:
        assert word in text, word
    assert actions.contacted(dialog.run) in text  # the tools are named in the dialog


def test_the_dialog_shows_the_exact_command_line_without_the_dry_run() -> None:
    dialog = actions.dialog_for(specs()["link dry"], SUBJECT, done(0, LINK_PLAN), FORWARD)
    assert f"ticket-work --actor={ACTOR} --json link -- {ID} {REF}" in "\n".join(dialog.lines)
    assert "--dry-run" not in "\n".join(dialog.lines)


def test_an_unchanged_plan_says_so_and_still_asks() -> None:
    plan = {**LINK_PLAN, "changed": False}
    dialog = actions.dialog_for(specs()["link dry"], SUBJECT, done(0, plan))
    assert "nothing to change" in "\n".join(dialog.lines)


@pytest.mark.parametrize(
    ("outcome", "shown"),
    [
        (done(20, error("not_linkable", "no")), "not_linkable"),
        (done(20, error("not_active", "item is merged")), "item is merged"),
        (done(2, error("human_only", "needs a human", code="invalid_argument")), "human_only"),
        (done(13, error(None, "waits")), "waiting for confirmation: c on this item"),
        (done(12, error(None, "forgectl failed", code="lower_failed")), "lower_failed"),
        (done(10, error(None, "no item", code="not_found")), "not_found"),
        (done(1, "not json at all", "traceback line"), "traceback line"),
        (done(0, "not json"), "no JSON"),
        (done(0, {**LINK_PLAN, "dry_run": False}), "not a dry run"),
        (done(0, {"dry_run": True}), "unexpected"),
        (done(0, [1, 2]), "no JSON"),
        (Outcome(None, "", "", timed_out=True), "timed out"),
        (Outcome(None, "", "", too_large=True), "too much output"),
        (Outcome(None, "", "", cancelled=True), "cancelled"),
        (Outcome(None, "", "", start_error="FileNotFoundError"), "could not be started"),
    ],
)
def test_a_refusal_shows_the_commands_own_reason_and_no_y(outcome: Outcome, shown: str) -> None:
    dialog = actions.dialog_for(specs()["link dry"], SUBJECT, outcome)
    assert dialog.kind == "refused" and dialog.run is None
    text = "\n".join(dialog.lines)
    assert shown in text, text
    assert "y runs" not in text and "escape closes" in text


def test_command_text_is_sanitized_in_the_dialog() -> None:
    hostile = "\x1b]52;c;ZXZpbA==\x07 [@click=app.quit]x[/] ‮ rtl"
    plan = {**LINK_PLAN, "link": {**LINK_PLAN["link"], "repo": hostile}}
    for outcome in (
        done(0, plan),
        done(20, error("not_active", hostile)),
        done(1, "", hostile * 3),
    ):
        dialog = actions.dialog_for(specs()["link dry"], SUBJECT, outcome)
        text = "\n".join(dialog.lines)
        assert "\x1b" not in text and "\x07" not in text and "‮" not in text
        assert "<U+001B>" in text or "<U+202E>" in text or dialog.kind == "confirm"


def test_a_huge_message_is_cut() -> None:
    dialog = actions.dialog_for(
        specs()["link dry"], SUBJECT, done(20, error("not_active", "m" * 100_000))
    )
    assert sum(len(line) for line in dialog.lines) < 10_000


def test_the_preview_is_information_only() -> None:
    dialog = actions.dialog_for(specs()["preview"], SUBJECT, done(0, SYNC_PLAN))
    text = "\n".join(dialog.lines)
    assert dialog.kind == "info" and dialog.run is None
    assert "pr_opened" in text and "pr_merged" in text and "y runs" not in text
    assert "ticket-queue" in text  # the tools the preview contacted are named


def test_a_preview_with_item_errors_shows_them() -> None:
    plan = json.loads(json.dumps(SYNC_PLAN))
    plan["errors"] = [{"step": "read", "code": "lower_failed", "message": "forgectl is down"}]
    plan["items"][0]["errors"] = [{"step": "rules", "code": "internal", "message": "boom"}]
    text = "\n".join(actions.dialog_for(specs()["preview"], SUBJECT, done(0, plan)).lines)
    assert "forgectl is down" in text and "boom" in text


# --- the result line ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "outcome", "shown"),
    [
        ("link", done(0, {**LINK_PLAN, "dry_run": False}), "linked"),
        ("link", done(0, {**LINK_PLAN, "dry_run": False, "changed": False}), "already linked"),
        ("unlink", done(0, {**UNLINK_PLAN, "dry_run": False}), "unlinked"),
        ("prune", done(0, {**PRUNE_PLAN, "dry_run": False}), "pruned"),
        ("resume answer", done(0, {"dry_run": False}), "resumed"),
        ("link", done(13, error(None)), "waiting for confirmation: c on this item"),
        ("prune", done(20, error("not_active", "not finished")), "refused (not_active)"),
        ("prune", done(20, error("busy", "lease")), "refused (busy)"),
        ("link", done(12, error(None, "forgectl down", "lower_failed")), "exited 12"),
        ("resume answer", Outcome(None, "", "", timed_out=True), "timed out after 120 seconds"),
        ("link", Outcome(None, "", "", too_large=True), "too much output"),
        ("link", done(1, "garbage", "oops"), "oops"),
    ],
)
def test_the_result_line_comes_from_the_envelope(name: str, outcome: Outcome, shown: str) -> None:
    text = actions.result_line(specs()[name], outcome)
    assert shown in text and "\n" not in text and len(text) <= 300


def test_the_result_line_never_shows_raw_output() -> None:
    raw = "\x1b[2J<script>RAW-OUTPUT"
    text = actions.result_line(specs()["link"], done(0, raw, raw))
    assert "RAW-OUTPUT" not in text and "\x1b" not in text
    text = actions.result_line(specs()["link"], done(1, raw, raw))
    assert "\x1b" not in text


def test_the_command_line_is_the_vector_that_runs_with_globals_and_the_separator() -> None:
    full = Forward(actor=ACTOR, config_path="/etc/tw.yaml", decision_ids=("d1",), verbose=True)
    for spec in (Spec("prune", ID), Spec("resume", ID, answer="x"), Spec("link", ID, REF)):
        line = actions.command_line(spec, full)
        assert line == "ticket-work " + " ".join(actions.argv(spec, full))
    assert "--config=/etc/tw.yaml --decision-id=d1 --verbose --actor=human:alex --json" in line
    assert " -- " in line


# --- the shape of a dry run's answer --------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "plan"),
    [
        ("unlink dry", {"dry_run": True}),
        ("unlink dry", {k: v for k, v in UNLINK_PLAN.items() if k != "ignored"}),
        ("unlink dry", {**UNLINK_PLAN, "changed": "yes"}),
        ("unlink dry", {**UNLINK_PLAN, "pr_id": 5}),
        ("unlink dry", {**UNLINK_PLAN, "work": None}),
        ("prune dry", {"dry_run": True, "removed": {}}),
        ("prune dry", {**PRUNE_PLAN, "removed": {**PRUNE_PLAN["removed"], "links": True}}),
        ("prune dry", {**PRUNE_PLAN, "removed": {**PRUNE_PLAN["removed"], "links": -1}}),
        ("prune dry", {k: v for k, v in PRUNE_PLAN.items() if k != "skipped"}),
        ("prune dry", {**PRUNE_PLAN, "skipped": True}),
        ("prune dry", {**PRUNE_PLAN, "warnings": "none"}),
        ("link dry", {k: v for k, v in LINK_PLAN.items() if k != "changed"}),
        ("link dry", {**LINK_PLAN, "link": {**LINK_PLAN["link"], "tier": None}}),
        ("link dry", {**LINK_PLAN, "promoted": 1}),
        ("preview", {"dry_run": True, "items": []}),
        ("preview", {**SYNC_PLAN, "errors": None}),
    ],
)
def test_an_answer_that_lacks_the_schemas_keys_or_types_is_a_refusal(name: str, plan: Any) -> None:
    dialog = actions.dialog_for(specs()[name], SUBJECT, done(0, plan), FORWARD)
    assert dialog.kind == "refused" and dialog.run is None
    assert "unexpected shape" in "\n".join(dialog.lines)


@pytest.mark.parametrize(
    "outcome",
    [
        Outcome(None, "", "", timed_out=True),
        Outcome(None, "", "", cancelled=True),
        Outcome(None, "", "", too_large=True),
    ],
)
@pytest.mark.parametrize("name", ["link", "unlink", "prune", "resume answer"])
def test_a_stopped_write_says_the_item_may_have_changed_and_the_list_was_read(
    name: str, outcome: Outcome
) -> None:
    text = actions.result_line(specs()[name], outcome)
    assert "may have changed" in text and "list was re-read" in text and len(text) <= 300


def test_a_write_that_never_started_does_not_claim_a_change() -> None:
    text = actions.result_line(
        specs()["link"], Outcome(None, "", "", start_error="FileNotFoundError")
    )
    assert "may have changed" not in text
