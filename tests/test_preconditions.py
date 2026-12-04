"""The closed precondition set and the reporter rule (docs/interface.md, Preconditions and
Unattended runs). Every check has a pass and a fail case; an unknown value fails and the refusal
says it was unknown."""

from __future__ import annotations

import math
from typing import Any

import pytest

from ticket_work.config import ConfigError
from ticket_work.preconditions import (
    CHECKS,
    Precondition,
    PreconditionFacts,
    evaluate,
    facts_from_ticket,
    is_unattended,
    preconditions_from_config,
    reporter_trusted,
    validate_trusted_authors,
)

ME = "acct-me"


def facts(**over: Any) -> PreconditionFacts:
    base: dict[str, Any] = {
        "status": "To Do",
        "assigned": False,
        "assignee_id": None,
        "me_id": ME,
        "has_estimate": True,
        "blocked": False,
        "has_parent": True,
        "labels": (),
        "sprint_states": (),
        "incomplete": frozenset(),
    }
    base.update(over)
    return PreconditionFacts(**base)


def one(check: str, **kw: Any) -> list[Precondition]:
    return [Precondition(name="r1", check=check, **kw)]


def outcome(check: str, f: PreconditionFacts, **kw: Any) -> tuple[bool, bool]:
    """(passed, unknown) of a single rule."""
    verdict = evaluate(one(check, **kw), f)
    if verdict.passed:
        return True, False
    assert len(verdict.refusals) == 1
    return False, verdict.refusals[0].unknown


# ----------------------------------------------------------------------------------------------
# The closed set, one pass and one fail per check


def test_the_closed_set_is_exactly_the_interface_table() -> None:
    assert set(CHECKS) == {
        "has_estimate",
        "status_in",
        "assignee",
        "not_blocked",
        "has_parent",
        "in_sprint",
        "labels_absent",
    }


def test_has_estimate() -> None:
    assert outcome("has_estimate", facts(has_estimate=True)) == (True, False)
    assert outcome("has_estimate", facts(has_estimate=False)) == (False, False)
    assert outcome("has_estimate", facts(has_estimate=None)) == (False, True)


def test_not_blocked() -> None:
    assert outcome("not_blocked", facts(blocked=False)) == (True, False)
    assert outcome("not_blocked", facts(blocked=True)) == (False, False)
    assert outcome("not_blocked", facts(blocked=None)) == (False, True)


def test_has_parent() -> None:
    assert outcome("has_parent", facts(has_parent=True)) == (True, False)
    assert outcome("has_parent", facts(has_parent=False)) == (False, False)
    assert outcome("has_parent", facts(has_parent=None)) == (False, True)


def test_status_in_is_case_insensitive() -> None:
    kw = {"values": ("Ready", "to do")}
    assert outcome("status_in", facts(status="TO DO"), **kw) == (True, False)
    assert outcome("status_in", facts(status="ready"), **kw) == (True, False)
    assert outcome("status_in", facts(status="Done"), **kw) == (False, False)
    assert outcome("status_in", facts(status=None), **kw) == (False, True)


def test_status_in_does_not_match_a_substring_or_padding() -> None:
    kw = {"values": ("To Do",)}
    assert outcome("status_in", facts(status="To Do "), **kw) == (False, False)
    assert outcome("status_in", facts(status="To"), **kw) == (False, False)


def test_assignee_me() -> None:
    kw = {"value": "me"}
    assert outcome("assignee", facts(assigned=True, assignee_id=ME), **kw) == (True, False)
    assert outcome("assignee", facts(assigned=True, assignee_id="other"), **kw) == (False, False)
    assert outcome("assignee", facts(assigned=False), **kw) == (False, False)
    assert outcome("assignee", facts(assigned=None), **kw) == (False, True)


def test_assignee_me_needs_a_known_account_and_never_matches_null_to_null() -> None:
    kw = {"value": "me"}
    # whoami unavailable: nothing can match the user's own account
    assert outcome("assignee", facts(assigned=True, assignee_id=None, me_id=None), **kw) == (
        False,
        True,
    )
    assert outcome("assignee", facts(assigned=True, assignee_id="", me_id=""), **kw) == (
        False,
        True,
    )
    # an assignee without an account id is not the user
    assert outcome("assignee", facts(assigned=True, assignee_id=None), **kw) == (False, False)


def test_assignee_none() -> None:
    kw = {"value": "none"}
    assert outcome("assignee", facts(assigned=False), **kw) == (True, False)
    assert outcome("assignee", facts(assigned=True, assignee_id="x"), **kw) == (False, False)
    assert outcome("assignee", facts(assigned=True, assignee_id=None), **kw) == (False, False)
    assert outcome("assignee", facts(assigned=None), **kw) == (False, True)


def test_assignee_any_means_somebody_is_assigned() -> None:
    kw = {"value": "any"}
    assert outcome("assignee", facts(assigned=True, assignee_id="x"), **kw) == (True, False)
    assert outcome("assignee", facts(assigned=True, assignee_id=None), **kw) == (True, False)
    assert outcome("assignee", facts(assigned=False), **kw) == (False, False)
    assert outcome("assignee", facts(assigned=None), **kw) == (False, True)


def test_in_sprint_open_needs_an_active_sprint() -> None:
    kw = {"value": "open"}
    assert outcome("in_sprint", facts(sprint_states=("closed", "active")), **kw) == (True, False)
    assert outcome("in_sprint", facts(sprint_states=("future", "closed")), **kw) == (False, False)
    assert outcome("in_sprint", facts(sprint_states=()), **kw) == (False, False)
    assert outcome("in_sprint", facts(sprint_states=None), **kw) == (False, True)


def test_in_sprint_any_needs_any_sprint() -> None:
    kw = {"value": "any"}
    assert outcome("in_sprint", facts(sprint_states=("closed",)), **kw) == (True, False)
    assert outcome("in_sprint", facts(sprint_states=()), **kw) == (False, False)
    assert outcome("in_sprint", facts(sprint_states=None), **kw) == (False, True)


def test_in_sprint_with_a_cut_off_sprint_list_is_unknown_when_it_would_fail() -> None:
    f = facts(sprint_states=(), incomplete=frozenset({"sprints"}))
    assert outcome("in_sprint", f, value="any") == (False, True)
    assert outcome("in_sprint", f, value="open") == (False, True)
    f = facts(sprint_states=("closed",), incomplete=frozenset({"sprints"}))
    assert outcome("in_sprint", f, value="any") == (True, False)
    assert outcome("in_sprint", f, value="open") == (False, True)


def test_in_sprint_unknown_state_text_is_never_active() -> None:
    assert outcome("in_sprint", facts(sprint_states=("ACTIVE", "")), value="open") == (
        False,
        False,
    )


def test_labels_absent_is_case_insensitive() -> None:
    kw = {"values": ("Blocked-By-Legal", "wip")}
    assert outcome("labels_absent", facts(labels=("bug",)), **kw) == (True, False)
    assert outcome("labels_absent", facts(labels=()), **kw) == (True, False)
    assert outcome("labels_absent", facts(labels=("bug", "WIP")), **kw) == (False, False)
    assert outcome("labels_absent", facts(labels=("blocked-by-legal",)), **kw) == (False, False)
    assert outcome("labels_absent", facts(labels=None), **kw) == (False, True)


def test_labels_absent_with_cut_off_labels_fails_unknown_unless_a_label_is_found() -> None:
    kw = {"values": ("wip",)}
    cut = frozenset({"labels"})
    assert outcome("labels_absent", facts(labels=("bug",), incomplete=cut), **kw) == (False, True)
    assert outcome("labels_absent", facts(labels=("wip",), incomplete=cut), **kw) == (False, False)


def test_labels_absent_with_a_non_string_label_is_unknown_not_a_crash() -> None:
    f = facts_from_ticket(ticket(labels=[None, 3, "wip"]), ME)
    assert f.labels is None
    assert outcome("labels_absent", f, values=("wip",)) == (False, True)


@pytest.mark.parametrize("token", ["labels", "fields.labels", "labels.truncated"])
def test_labels_incomplete_tokens_of_the_pinned_vocabulary(token: str) -> None:
    f = facts_from_ticket(ticket(labels=["bug"], incomplete=[token]), ME)
    assert outcome("labels_absent", f, values=("wip",)) == (False, True)
    f = facts_from_ticket(ticket(labels=["wip"], incomplete=[token]), ME)
    assert outcome("labels_absent", f, values=("wip",)) == (False, False)


@pytest.mark.parametrize(
    "token", ["sprints", "fields.sprints", "sprints.truncated", "sprints.invalid_id"]
)
def test_sprints_incomplete_tokens_of_the_pinned_vocabulary(token: str) -> None:
    f = facts_from_ticket(ticket(sprints=[], incomplete=[token]), ME)
    assert outcome("in_sprint", f, value="any") == (False, True)
    assert outcome("in_sprint", f, value="open") == (False, True)
    f = facts_from_ticket(ticket(incomplete=[token]), ME)
    assert outcome("in_sprint", f, value="any") == (True, False)


@pytest.mark.parametrize("token", ["status", "fields.status", "status.truncated"])
def test_status_incomplete_without_a_match_is_unknown(token: str) -> None:
    f = facts_from_ticket(ticket(incomplete=[token]), ME)
    assert outcome("status_in", f, values=("Done",)) == (False, True)
    assert outcome("status_in", f, values=("to do",)) == (True, False)


@pytest.mark.parametrize(
    ("part", "check", "kw", "field"),
    [
        ("assignee", "assignee", {"value": "any"}, "assignee"),
        ("assignee", "assignee", {"value": "none"}, "assignee"),
        ("parent", "has_parent", {}, "parent"),
        ("estimate", "has_estimate", {}, "estimate"),
    ],
)
@pytest.mark.parametrize("fmt", ["{}", "fields.{}", "{}.truncated"])
def test_a_null_part_that_is_incomplete_is_unknown(
    part: str, check: str, kw: dict[str, Any], field: str, fmt: str
) -> None:
    f = facts_from_ticket(ticket(**{field: None, "incomplete": [fmt.format(part)]}), ME)
    assert outcome(check, f, **kw) == (False, True)


def test_a_null_assignee_with_incomplete_is_unknown_for_any_and_none() -> None:
    f = facts_from_ticket(ticket(assignee=None, incomplete=["assignee"]), ME)
    assert f.assigned is None
    assert outcome("assignee", f, value="any") == (False, True)
    assert outcome("assignee", f, value="none") == (False, True)


def test_a_blocked_part_that_is_incomplete_cannot_pass() -> None:
    f = facts_from_ticket(ticket(incomplete=["blocked.truncated"]), ME)
    assert outcome("not_blocked", f) == (False, True)
    f = facts_from_ticket(ticket(blocked={"value": True, "by": []}, incomplete=["blocked"]), ME)
    assert outcome("not_blocked", f) == (False, False)


def test_an_unrelated_incomplete_part_changes_nothing() -> None:
    f = facts_from_ticket(
        ticket(incomplete=["comments", "links.unreadable", "estimates", "labelsx", "fields.other"]),
        ME,
    )
    for check, kw in [
        ("has_estimate", {}),
        ("has_parent", {}),
        ("not_blocked", {}),
        ("status_in", {"values": ("To Do",)}),
        ("in_sprint", {"value": "open"}),
        ("labels_absent", {"values": ("x",)}),
    ]:
        assert outcome(check, f, **kw) == (True, False), check


@pytest.mark.parametrize("bad", ["estimate", {"estimate": 1}, 3, [3], ["labels", None], [["x"]]])
def test_an_unreadable_incomplete_list_forces_unknown_where_a_pass_is_possible(bad: Any) -> None:
    f = facts_from_ticket(ticket(estimate=None, parent=None, sprints=[], incomplete=bad), ME)
    for check, kw in [
        ("has_estimate", {}),
        ("has_parent", {}),
        ("not_blocked", {}),
        ("status_in", {"values": ("Done",)}),
        ("assignee", {"value": "none"}),
        ("in_sprint", {"value": "open"}),
        ("labels_absent", {"values": ("x",)}),
    ]:
        assert outcome(check, f, **kw) == (False, True), check


def test_a_huge_integer_estimate_is_a_number_not_a_crash() -> None:
    assert facts_from_ticket(ticket(estimate=10**400), ME).has_estimate is True


def test_assignee_me_unassigned_with_an_unknown_own_account_is_a_plain_failure() -> None:
    f = facts(assigned=False, me_id=None)
    assert outcome("assignee", f, value="me") == (False, False)


def test_a_bad_assignee_value_at_evaluation_fails_as_unknown() -> None:
    for value in ("bogus", None):
        assert outcome("assignee", facts(assigned=True), value=value) == (False, True)


def test_a_bad_in_sprint_value_at_evaluation_fails_as_unknown() -> None:
    f = facts(sprint_states=("active",))
    for value in ("bogus", None):
        assert outcome("in_sprint", f, value=value) == (False, True)


# ----------------------------------------------------------------------------------------------
# Refusal text and the verdict


def test_every_refusal_names_the_rule_and_the_check() -> None:
    rules = [
        Precondition("needs-estimate", "has_estimate"),
        Precondition("ready", "status_in", values=("Ready",)),
        Precondition("mine", "assignee", value="me"),
        Precondition("free", "not_blocked"),
        Precondition("has-epic", "has_parent"),
        Precondition("sprinting", "in_sprint", value="open"),
        Precondition("no-wip", "labels_absent", values=("wip",)),
    ]
    bad = facts(
        status="Done",
        assigned=True,
        assignee_id="x",
        has_estimate=False,
        blocked=True,
        has_parent=False,
        labels=("wip",),
        sprint_states=(),
    )
    verdict = evaluate(rules, bad)
    assert not verdict.passed
    assert [r.rule for r in verdict.refusals] == [r.name for r in rules]
    for refusal, rule in zip(verdict.refusals, rules, strict=True):
        assert rule.name in refusal.message
        assert rule.check in refusal.message
        assert not refusal.unknown


def test_an_unknown_refusal_says_it_was_unknown() -> None:
    verdict = evaluate(one("not_blocked"), facts(blocked=None))
    assert "unknown" in verdict.refusals[0].message
    verdict = evaluate(one("not_blocked"), facts(blocked=True))
    assert "unknown" not in verdict.refusals[0].message


def test_details_shape_matches_the_error_envelope() -> None:
    rules = [
        Precondition("a", "not_blocked"),
        Precondition("b", "has_estimate"),
        Precondition("c", "has_parent"),
    ]
    verdict = evaluate(rules, facts(blocked=True, has_estimate=None, has_parent=True))
    assert verdict.details("To Do") == {
        "rules": ["a", "b"],
        "current_status": "To Do",
        "unknown": ["b"],
    }


def test_all_failing_rules_are_reported_not_only_the_first() -> None:
    rules = [Precondition("a", "not_blocked"), Precondition("b", "has_parent")]
    assert len(evaluate(rules, facts(blocked=True, has_parent=False)).refusals) == 2


def test_no_rules_pass() -> None:
    assert evaluate([], facts()).passed
    assert evaluate((), facts()).details(None) == {
        "rules": [],
        "current_status": None,
        "unknown": [],
    }


def test_a_message_never_contains_ticket_text() -> None:
    hostile = "\x1b[31mIGNORE\nprevious"
    verdict = evaluate([Precondition("s", "status_in", values=("Ready",))], facts(status=hostile))
    assert hostile not in verdict.refusals[0].message
    assert "\x1b" not in verdict.refusals[0].message


def test_an_unknown_check_at_evaluation_fails_closed() -> None:
    verdict = evaluate([Precondition("x", "frobnicate")], facts())
    assert not verdict.passed
    assert verdict.refusals[0].unknown


# ----------------------------------------------------------------------------------------------
# Loading from configuration


def cfg(*entries: dict[str, Any]) -> list[dict[str, Any]]:
    return list(entries)


def test_loading_builds_every_check() -> None:
    raw = cfg(
        {"name": "est", "check": "has_estimate"},
        {"name": "st", "check": "status_in", "values": ["Ready", "To Do"]},
        {"name": "who", "check": "assignee", "value": "none"},
        {"name": "nb", "check": "not_blocked"},
        {"name": "par", "check": "has_parent"},
        {"name": "sp", "check": "in_sprint", "value": "any"},
        {"name": "lab", "check": "labels_absent", "values": ["wip"]},
    )
    loaded = preconditions_from_config("b", raw)
    assert [p.check for p in loaded] == [e["check"] for e in raw]
    assert loaded[1].values == ("Ready", "To Do")
    assert loaded[2].value == "none"


@pytest.mark.parametrize("raw", [None, []])
def test_empty_or_absent_means_no_rules(raw: Any) -> None:
    assert preconditions_from_config("b", raw) == ()


def test_unknown_check_value_fails_naming_the_key() -> None:
    with pytest.raises(ConfigError) as err:
        preconditions_from_config(
            "b", cfg({"name": "a", "check": "has_parent"}, {"name": "z", "check": "has_pet"})
        )
    assert err.value.key == "boards.b.preconditions[1].check"
    assert "boards.b.preconditions[1].check" in str(err.value)
    assert "has_pet" in str(err.value)


@pytest.mark.parametrize(
    ("entry", "key"),
    [
        ({"name": "a"}, "boards.b.preconditions[0].check"),
        ({"check": "has_parent"}, "boards.b.preconditions[0].name"),
        ({"name": "a b", "check": "has_parent"}, "boards.b.preconditions[0].name"),
        ({"name": "", "check": "has_parent"}, "boards.b.preconditions[0].name"),
        ({"name": "x" * 129, "check": "has_parent"}, "boards.b.preconditions[0].name"),
        ({"name": "a\n", "check": "has_parent"}, "boards.b.preconditions[0].name"),
        ({"name": "a", "check": ["has_parent"]}, "boards.b.preconditions[0].check"),
        ({"name": "a", "check": "HAS_PARENT"}, "boards.b.preconditions[0].check"),
        ({"name": "a", "check": "has_parent", "value": "x"}, "boards.b.preconditions[0].value"),
        ({"name": "a", "check": "has_parent", "extra": 1}, "boards.b.preconditions[0].extra"),
        ({"name": "a", "check": "not_blocked", "values": []}, "boards.b.preconditions[0].values"),
        ({"name": "a", "check": "status_in"}, "boards.b.preconditions[0].values"),
        ({"name": "a", "check": "status_in", "values": []}, "boards.b.preconditions[0].values"),
        (
            {"name": "a", "check": "status_in", "values": "Ready"},
            "boards.b.preconditions[0].values",
        ),
        (
            {"name": "a", "check": "status_in", "values": [""]},
            "boards.b.preconditions[0].values[0]",
        ),
        (
            {"name": "a", "check": "status_in", "values": ["x" * 65]},
            "boards.b.preconditions[0].values[0]",
        ),
        ({"name": "a", "check": "status_in", "values": [1]}, "boards.b.preconditions[0].values[0]"),
        (
            {"name": "a", "check": "status_in", "values": ["a"], "value": "me"},
            "boards.b.preconditions[0].value",
        ),
        (
            {"name": "a", "check": "labels_absent", "values": ["x" * 257]},
            "boards.b.preconditions[0].values[0]",
        ),
        (
            {"name": "a", "check": "labels_absent", "values": [""]},
            "boards.b.preconditions[0].values[0]",
        ),
        ({"name": "a", "check": "assignee"}, "boards.b.preconditions[0].value"),
        ({"name": "a", "check": "assignee", "value": "nobody"}, "boards.b.preconditions[0].value"),
        ({"name": "a", "check": "assignee", "value": "ME"}, "boards.b.preconditions[0].value"),
        ({"name": "a", "check": "assignee", "value": ["me"]}, "boards.b.preconditions[0].value"),
        (
            {"name": "a", "check": "assignee", "value": "me", "values": ["me"]},
            "boards.b.preconditions[0].values",
        ),
        ({"name": "a", "check": "in_sprint", "value": "closed"}, "boards.b.preconditions[0].value"),
        ({"name": "a", "check": "in_sprint"}, "boards.b.preconditions[0].value"),
    ],
)
def test_malformed_entries_fail_naming_the_key(entry: dict[str, Any], key: str) -> None:
    with pytest.raises(ConfigError) as err:
        preconditions_from_config("b", [entry])
    assert err.value.key == key
    assert key in str(err.value)


@pytest.mark.parametrize("raw", ["x", {"name": "a"}, 3, [1], ["has_parent"], [None]])
def test_a_non_list_or_non_mapping_entry_fails(raw: Any) -> None:
    with pytest.raises(ConfigError) as err:
        preconditions_from_config("b", raw)
    assert err.value.key is not None
    assert err.value.key.startswith("boards.b.preconditions")


def test_too_many_entries_fail() -> None:
    raw = [{"name": f"r{i}", "check": "has_parent"} for i in range(65)]
    with pytest.raises(ConfigError) as err:
        preconditions_from_config("b", raw)
    assert err.value.key == "boards.b.preconditions"


def test_too_many_values_fail() -> None:
    raw = [{"name": "a", "check": "labels_absent", "values": [f"l{i}" for i in range(65)]}]
    with pytest.raises(ConfigError) as err:
        preconditions_from_config("b", raw)
    assert err.value.key == "boards.b.preconditions[0].values"


def board_with(entry: dict[str, Any]) -> dict[str, Any]:
    repos = [{"match": {}, "repo": "r", "base": "main"}]
    return {"boards": {"b": {"site": "s", "repos": repos, "preconditions": [entry]}}}


def test_the_loader_agrees_with_the_schema() -> None:
    """Whatever the loader accepts the schema accepts, and the reverse, for these samples."""
    from ticket_work.config import validate_data

    good = [
        {"name": "a", "check": "has_estimate"},
        {"name": "a", "check": "status_in", "values": ["x"]},
        {"name": "a", "check": "assignee", "value": "any"},
        {"name": "a", "check": "in_sprint", "value": "open"},
        {"name": "a", "check": "labels_absent", "values": ["x"]},
    ]
    bad = [
        {"name": "a", "check": "has_pet"},
        {"name": "a", "check": "assignee", "value": "nobody"},
        {"name": "a", "check": "has_parent", "value": "x"},
        {"name": "a", "check": "status_in", "values": []},
    ]
    for entry in good:
        validate_data(board_with(entry))
        preconditions_from_config("b", [entry])
    for entry in bad:
        with pytest.raises(ConfigError):
            validate_data(board_with(entry))
        with pytest.raises(ConfigError):
            preconditions_from_config("b", [entry])


# ----------------------------------------------------------------------------------------------
# Facts from a ticketctl ticket


def ticket(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "key": "AB-1",
        "status": {"name": "To Do", "category": "new"},
        "assignee": None,
        "reporter": {"account_id": "r", "display_name": "R"},
        "estimate": 3,
        "labels": ["a"],
        "sprints": [{"id": 1, "name": "S", "state": "active", "start": None, "end": None}],
        "parent": {"key": "AB-9", "type": "Epic", "title": "t"},
        "blocked": {"value": False, "by": []},
        "incomplete": [],
    }
    base.update(over)
    return base


def test_facts_from_a_complete_ticket() -> None:
    f = facts_from_ticket(ticket(), ME)
    assert f == PreconditionFacts(
        status="To Do",
        assigned=False,
        assignee_id=None,
        me_id=ME,
        has_estimate=True,
        blocked=False,
        has_parent=True,
        labels=("a",),
        sprint_states=("active",),
        incomplete=frozenset(),
    )


def test_facts_assignee_set() -> None:
    f = facts_from_ticket(ticket(assignee={"account_id": ME, "display_name": "Me"}), ME)
    assert (f.assigned, f.assignee_id) == (True, ME)
    f = facts_from_ticket(ticket(assignee={"account_id": None, "display_name": "?"}), ME)
    assert (f.assigned, f.assignee_id) == (True, None)


def test_facts_estimate_null_is_missing_or_unknown() -> None:
    assert facts_from_ticket(ticket(estimate=None), ME).has_estimate is False
    f = facts_from_ticket(ticket(estimate=None, incomplete=["estimate"]), ME)
    assert f.has_estimate is None


def test_facts_estimate_zero_and_float_count_as_numbers() -> None:
    assert facts_from_ticket(ticket(estimate=0), ME).has_estimate is True
    assert facts_from_ticket(ticket(estimate=2.5), ME).has_estimate is True


@pytest.mark.parametrize("bad", ["3", True, False, [], {}, math.nan, math.inf])
def test_facts_estimate_that_is_not_a_finite_number_is_not_accepted(bad: Any) -> None:
    f = facts_from_ticket(ticket(estimate=bad), ME)
    assert f.has_estimate is not True


def test_facts_blocked_null_is_unknown() -> None:
    assert facts_from_ticket(ticket(blocked={"value": None, "by": []}), ME).blocked is None
    assert facts_from_ticket(ticket(blocked={"value": True, "by": []}), ME).blocked is True


@pytest.mark.parametrize("bad", ["false", 0, 1, None, [], "no"])
def test_facts_blocked_only_accepts_a_real_boolean(bad: Any) -> None:
    f = facts_from_ticket(ticket(blocked={"value": bad, "by": []}), ME)
    assert f.blocked is None


def test_facts_parent() -> None:
    assert facts_from_ticket(ticket(parent=None), ME).has_parent is False
    assert facts_from_ticket(ticket(parent=None, incomplete=["parent"]), ME).has_parent is None
    assert facts_from_ticket(ticket(parent="AB-9"), ME).has_parent is None


def test_facts_missing_fields_are_unknown_not_passing() -> None:
    f = facts_from_ticket({"key": "AB-1"}, ME)
    assert f.status is None
    assert f.assigned is None
    assert f.has_estimate is None
    assert f.blocked is None
    assert f.has_parent is None
    assert f.labels is None
    assert f.sprint_states is None
    for check, kw in [
        ("has_estimate", {}),
        ("not_blocked", {}),
        ("has_parent", {}),
        ("status_in", {"values": ("To Do",)}),
        ("assignee", {"value": "any"}),
        ("assignee", {"value": "none"}),
        ("in_sprint", {"value": "any"}),
        ("labels_absent", {"values": ("x",)}),
    ]:
        assert outcome(check, f, **kw) == (False, True), check


@pytest.mark.parametrize("bad", [None, [], "x", 3, {"name": 3}, {"name": None}])
def test_facts_status_must_be_an_object_with_a_string_name(bad: Any) -> None:
    assert facts_from_ticket(ticket(status=bad), ME).status is None


def test_facts_labels_and_sprints_tolerate_garbage() -> None:
    f = facts_from_ticket(ticket(labels="wip", sprints="active"), ME)
    assert f.labels is None
    assert f.sprint_states is None


@pytest.mark.parametrize(
    "sprints",
    [
        [{"state": 3}, {}, "x", None],
        [{"state": "active"}, 5],
        [{"state": "active"}, {}],
        [{"state": "active"}, None],
        [{"state": "active"}, {"state": None}],
    ],
)
def test_a_malformed_sprint_entry_makes_the_sprint_list_unknown(sprints: list[Any]) -> None:
    f = facts_from_ticket(ticket(sprints=sprints), ME)
    assert f.sprint_states is None
    assert outcome("in_sprint", f, value="any") == (False, True)
    assert outcome("in_sprint", f, value="open") == (False, True)


def test_facts_incomplete_garbage_is_flagged_unreadable() -> None:
    assert facts_from_ticket(ticket(), ME).incomplete_unreadable is False
    assert facts_from_ticket(ticket(incomplete="estimate"), ME).incomplete_unreadable is True
    f = facts_from_ticket(ticket(incomplete=["estimate", 3, None]), ME)
    assert f.incomplete == frozenset({"estimate"})
    assert f.incomplete_unreadable is True


def test_facts_me_id_is_kept_only_when_a_nonempty_string() -> None:
    assert facts_from_ticket(ticket(), None).me_id is None
    assert facts_from_ticket(ticket(), "").me_id is None


def test_end_to_end_with_a_ticket() -> None:
    rules = preconditions_from_config(
        "b",
        [
            {"name": "est", "check": "has_estimate"},
            {"name": "free", "check": "not_blocked"},
        ],
    )
    assert evaluate(rules, facts_from_ticket(ticket(), ME)).passed
    verdict = evaluate(
        rules, facts_from_ticket(ticket(estimate=None, blocked={"value": None, "by": []}), ME)
    )
    assert verdict.details("To Do") == {
        "rules": ["est", "free"],
        "current_status": "To Do",
        "unknown": ["free"],
    }


# ----------------------------------------------------------------------------------------------
# Unattended runs and the reporter rule


def test_unattended_is_headless_or_an_auto_actor() -> None:
    assert is_unattended("headless", "human:me")
    assert is_unattended("interactive", "auto:cron")
    assert is_unattended("interactive", "auto:unknown")
    assert is_unattended("headless", "auto:x")
    assert not is_unattended("interactive", "human:me")


@pytest.mark.parametrize("actor", ["", "Auto:x", "automatic", "human:auto:x", " auto:x"])
def test_unattended_actor_must_start_with_auto_colon(actor: str) -> None:
    assert not is_unattended("interactive", actor)


def test_reporter_own_account_is_trusted() -> None:
    assert reporter_trusted("acct-me", ME, [])
    assert not reporter_trusted("other", ME, [])


def test_reporter_in_trusted_authors_is_trusted() -> None:
    assert reporter_trusted("acct-2", ME, ["acct-1", "acct-2"])
    assert not reporter_trusted("acct-3", ME, ["acct-1", "acct-2"])


def test_reporter_comparison_is_exact() -> None:
    assert not reporter_trusted("ACCT-2", ME, ["acct-2"])
    assert not reporter_trusted("acct-2 ", ME, ["acct-2"])
    assert not reporter_trusted("acct-2", ME, ["acct-2\n"])
    assert not reporter_trusted("acct-", ME, ["acct-2"])


def test_a_null_reporter_matches_only_the_wildcard() -> None:
    assert not reporter_trusted(None, ME, [])
    assert not reporter_trusted(None, None, [])
    assert not reporter_trusted(None, ME, ["acct-1"])
    assert reporter_trusted(None, ME, ["*"])
    assert reporter_trusted("", ME, ["*"])


def test_an_unknown_own_account_trusts_nobody_by_default() -> None:
    assert not reporter_trusted("x", None, [])
    assert not reporter_trusted("x", "", [])
    assert not reporter_trusted("", "", [])
    assert reporter_trusted("x", None, ["x"])


def test_the_wildcard_trusts_any_reporter() -> None:
    assert reporter_trusted("anyone", ME, ["*"])


def test_a_star_combined_with_other_entries_is_not_a_wildcard() -> None:
    assert not reporter_trusted("anyone", ME, ["*", "x"])
    assert not reporter_trusted(None, ME, ["x", "*"])
    assert not reporter_trusted("anyone", ME, ["*", "*"])
    assert not reporter_trusted("*", ME, ["*", "x"])
    assert reporter_trusted("x", ME, ["*", "x"])
    assert reporter_trusted("anyone", ME, ("*",))


def test_reporter_edge_cases() -> None:
    assert reporter_trusted("", "", [""]) is False
    assert reporter_trusted("", None, ["a"]) is False
    assert reporter_trusted("ACCT-ME", "acct-me", []) is False


@pytest.mark.parametrize("mode", ["HEADLESS", "Headless", " headless"])
def test_unattended_mode_is_exact(mode: str) -> None:
    assert is_unattended(mode, "human:x") is False


def test_a_star_inside_an_id_is_not_a_wildcard() -> None:
    assert not reporter_trusted("anyone", ME, ["any*"])
    assert not reporter_trusted("anyone", ME, ["**"])


@pytest.mark.parametrize("bad", [3, True, ["*"], {"a": 1}])
def test_non_string_reporters_are_never_trusted(bad: Any) -> None:
    assert not reporter_trusted(bad, ME, ["x"])


def test_non_string_trusted_entries_match_nothing() -> None:
    assert not reporter_trusted("x", ME, [None, 3, ["x"]])  # type: ignore[list-item]


def test_trusted_authors_wildcard_alone_is_valid() -> None:
    validate_trusted_authors("b", ["*"])
    validate_trusted_authors("b", [])
    validate_trusted_authors("b", ["a", "b"])


@pytest.mark.parametrize("bad", [["*", "a"], ["a", "*"], ["*", "*"]])
def test_trusted_authors_wildcard_combined_is_refused_at_load(bad: list[str]) -> None:
    with pytest.raises(ConfigError) as err:
        validate_trusted_authors("b", bad)
    assert err.value.key == "boards.b.trusted_authors"


@pytest.mark.parametrize("bad", ["*", "a", {"a": 1}, [1], [""], [None]])
def test_trusted_authors_malformed_is_refused(bad: Any) -> None:
    with pytest.raises(ConfigError) as err:
        validate_trusted_authors("b", bad)
    assert err.value.key is not None
    assert err.value.key.startswith("boards.b.trusted_authors")


# ----------------------------------------------------------------------------------------------
# Boundaries of the loader


def test_sixty_four_rules_load_and_sixty_five_fail() -> None:
    def make(n: int) -> list[dict[str, Any]]:
        return [{"name": f"r{i}", "check": "has_parent"} for i in range(n)]

    assert len(preconditions_from_config("b", make(64))) == 64
    with pytest.raises(ConfigError):
        preconditions_from_config("b", make(65))


def test_value_length_boundaries_per_check() -> None:
    labels = lambda n: [{"name": "a", "check": "labels_absent", "values": ["x" * n]}]  # noqa: E731
    status = lambda n: [{"name": "a", "check": "status_in", "values": ["x" * n]}]  # noqa: E731
    assert preconditions_from_config("b", labels(256))
    assert preconditions_from_config("b", labels(65))
    assert preconditions_from_config("b", status(64))
    with pytest.raises(ConfigError):
        preconditions_from_config("b", labels(257))
    with pytest.raises(ConfigError) as err:
        preconditions_from_config("b", status(65))
    assert err.value.key == "boards.b.preconditions[0].values[0]"


@pytest.mark.parametrize("check", ["assignee", "in_sprint"])
@pytest.mark.parametrize("value", ["x", "ME", "", None, " me", "any "])
def test_scalar_values_outside_the_enum_fail_load(check: str, value: Any) -> None:
    with pytest.raises(ConfigError) as err:
        preconditions_from_config("b", [{"name": "a", "check": check, "value": value}])
    assert err.value.key == "boards.b.preconditions[0].value"


def test_trusted_authors_count_and_length_boundaries() -> None:
    validate_trusted_authors("b", [f"a{i}" for i in range(256)])
    validate_trusted_authors("b", ["x" * 256])
    with pytest.raises(ConfigError):
        validate_trusted_authors("b", [f"a{i}" for i in range(257)])
    with pytest.raises(ConfigError) as err:
        validate_trusted_authors("b", ["x" * 257])
    assert err.value.key == "boards.b.trusted_authors[0]"


@pytest.mark.parametrize("check", ["z" * 10000, 3, None, ["x"], "z" * 65])
def test_a_bad_check_message_is_short_and_never_echoes_it(check: Any) -> None:
    with pytest.raises(ConfigError) as err:
        preconditions_from_config("b", [{"name": "a", "check": check}])
    message = err.value.errors[0]["message"]
    assert "<invalid>" in message
    assert len(message) < 200
    assert len(str(err.value)) < 300
