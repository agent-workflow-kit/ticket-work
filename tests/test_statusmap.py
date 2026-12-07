"""Status map rule loading and event evaluation (docs/interface.md, Status map)."""

from __future__ import annotations

import random
from typing import Any

import pytest

from ticket_work.config import ConfigError
from ticket_work.events import PR_EVENT_ORDER, Event
from ticket_work.statusmap import (
    Rule,
    StatusMap,
    StoredEvent,
    evaluate_due,
    guard_passes,
    needs_reevaluation,
    rule_hash,
    status_map_from_config,
)

STARTED = {"to": "Doing", "from": ["Todo"]}


def load(raw: Any, default_confirm: str = "ask") -> StatusMap:
    return status_map_from_config("main", raw, default_confirm)


def ev(name: str, key: str = "once") -> Event:
    return Event(name, key)


# ----------------------------------------------------------------------------------------------
# Loading


def test_loads_every_field() -> None:
    smap = load(
        {
            "started": {**STARTED, "sprint": "open", "assign": "me", "confirm": "auto"},
            "pr_merged": {
                "to": "Done",
                "from": ["Review", "Review", "Doing"],
                "resolution": "Fixed",
                "comment": True,
            },
        }
    )
    started, merged = smap.rules["started"], smap.rules["pr_merged"]
    assert (started.to, started.from_, started.confirm) == ("Doing", ("Todo",), "auto")
    assert (started.assign, started.sprint) == ("me", "open")
    assert merged.from_ == ("Review", "Doing")  # duplicates dropped, order kept
    assert (merged.resolution, merged.comment, merged.confirm) == ("Fixed", True, "ask")


def test_empty_and_missing_map_load() -> None:
    assert load({}).rules == {}
    assert load(None).rules == {}


def test_default_confirm_fills_rules_without_one() -> None:
    assert load({"pr_opened": {"to": "X"}}, "auto").rules["pr_opened"].confirm == "auto"


def test_non_started_from_is_optional() -> None:
    assert load({"pr_opened": {"to": "X"}}).rules["pr_opened"].from_ is None


def bad(raw: Any, key: str, default_confirm: str = "ask") -> None:
    with pytest.raises(ConfigError) as info:
        load(raw, default_confirm)
    assert info.value.key == key
    assert key in str(info.value)


@pytest.mark.parametrize(
    ("raw", "key"),
    [
        ([], "boards.main.status_map"),
        ({"pr_openned": {"to": "X"}}, "boards.main.status_map.pr_openned"),
        ({"pr_opened": "X"}, "boards.main.status_map.pr_opened"),
        ({"pr_opened": {}}, "boards.main.status_map.pr_opened.to"),
        ({"pr_opened": {"to": ""}}, "boards.main.status_map.pr_opened.to"),
        ({"pr_opened": {"to": 5}}, "boards.main.status_map.pr_opened.to"),
        ({"pr_opened": {"to": "x" * 65}}, "boards.main.status_map.pr_opened.to"),
        ({"pr_opened": {"to": "A\nB"}}, "boards.main.status_map.pr_opened.to"),
        ({"pr_opened": {"to": "X", "extra": 1}}, "boards.main.status_map.pr_opened.extra"),
        ({"pr_opened": {"to": "X", "sprint": "open"}}, "boards.main.status_map.pr_opened.sprint"),
        ({"pr_opened": {"to": "X", "from": []}}, "boards.main.status_map.pr_opened.from"),
        ({"pr_opened": {"to": "X", "from": "A"}}, "boards.main.status_map.pr_opened.from"),
        ({"pr_opened": {"to": "X", "from": ["A"] * 33}}, "boards.main.status_map.pr_opened.from"),
        ({"pr_opened": {"to": "X", "from": ["A", ""]}}, "boards.main.status_map.pr_opened.from[1]"),
        ({"pr_opened": {"to": "X", "assign": "none"}}, "boards.main.status_map.pr_opened.assign"),
        ({"pr_opened": {"to": "X", "assign": "acct-1"}}, "boards.main.status_map.pr_opened.assign"),
        ({"pr_opened": {"to": "X", "assign": None}}, "boards.main.status_map.pr_opened.assign"),
        (
            {"pr_opened": {"to": "X", "confirm": "maybe"}},
            "boards.main.status_map.pr_opened.confirm",
        ),
        ({"pr_opened": {"to": "X", "comment": "yes"}}, "boards.main.status_map.pr_opened.comment"),
        (
            {"pr_opened": {"to": "X", "resolution": ""}},
            "boards.main.status_map.pr_opened.resolution",
        ),
        (
            {"pr_opened": {"to": "X", "resolution": 3}},
            "boards.main.status_map.pr_opened.resolution",
        ),
        ({"started": {"to": "X"}}, "boards.main.status_map.started.from"),
        (
            {"started": {"to": "X", "from": ["A"], "confirm": "never"}},
            "boards.main.status_map.started.confirm",
        ),
        ({"started": {**STARTED, "sprint": "later"}}, "boards.main.status_map.started.sprint"),
        ({"started": {**STARTED, "sprint": 0}}, "boards.main.status_map.started.sprint"),
        ({"started": {**STARTED, "sprint": True}}, "boards.main.status_map.started.sprint"),
    ],
)
def test_bad_shape_fails_at_load_naming_the_key(raw: Any, key: str) -> None:
    bad(raw, key)


def test_started_with_default_confirm_never_fails() -> None:
    bad({"started": STARTED}, "boards.main.status_map.started.confirm", "never")


def test_other_rules_may_be_never_by_default() -> None:
    assert load({"pr_opened": {"to": "X"}}, "never").rules["pr_opened"].confirm == "never"


def test_bad_default_confirm_is_named() -> None:
    bad({}, "defaults.confirm", "sometimes")


def test_numeric_sprint_id_is_accepted() -> None:
    assert load({"started": {**STARTED, "sprint": 7}}).rules["started"].sprint == 7


def test_rule_hash_changes_with_any_field() -> None:
    base = load({"pr_opened": {"to": "X", "from": ["A"]}}).rules["pr_opened"]
    assert rule_hash(base) == rule_hash(
        load({"pr_opened": {"to": "X", "from": ["A"]}}).rules["pr_opened"]
    )
    for edited in (
        {"to": "Y", "from": ["A"]},
        {"to": "X", "from": ["B"]},
        {"to": "X"},
        {"to": "X", "from": ["A"], "confirm": "auto"},
        {"to": "X", "from": ["A"], "comment": True},
        {"to": "X", "from": ["A"], "resolution": "R"},
        {"to": "X", "from": ["A"], "assign": "me"},
    ):
        assert rule_hash(load({"pr_opened": edited}).rules["pr_opened"]) != rule_hash(base)


# ----------------------------------------------------------------------------------------------
# Evaluation scenarios

CHAIN = {
    "pr_opened": {"to": "Review", "from": ["Doing"]},
    "pr_merged": {"to": "Done", "from": ["Review"], "resolution": "Fixed"},
}


def outcomes(smap: StatusMap, due: list[Event], live: str | None) -> dict[str, str | None]:
    return {e.event.name: e.skip_reason for e in evaluate_due(smap, due, live)}


def test_opened_and_merged_in_one_sync_applies_merged_through_the_chain() -> None:
    result = evaluate_due(load(CHAIN), [ev("pr_opened"), ev("pr_merged", "abc")], "Doing")
    assert [(e.event.name, e.skip_reason) for e in result] == [
        ("pr_opened", "caught_up"),
        ("pr_merged", None),
    ]
    assert result[1].rule is not None and result[1].rule.to == "Done"


def test_chain_does_not_open_a_gap() -> None:
    assert outcomes(load(CHAIN), [ev("pr_opened"), ev("pr_merged", "a")], "Todo") == {
        "pr_opened": "caught_up",
        "pr_merged": "from_mismatch",
    }


def test_merged_alone_with_a_from_no_earlier_rule_produces_mismatches() -> None:
    smap = load({"pr_merged": {"to": "Done", "from": ["Review"]}})
    assert outcomes(smap, [ev("pr_merged", "a")], "Doing") == {"pr_merged": "from_mismatch"}


def test_from_mismatch_then_a_status_change_is_reevaluated() -> None:
    smap = load(CHAIN)
    rule = smap.rules["pr_merged"]
    first = evaluate_due(smap, [ev("pr_merged", "a")], "Doing")[0]
    assert first.skip_reason == "from_mismatch"
    stored = StoredEvent("skipped", "from_mismatch", rule_hash(rule), "Doing")
    assert not needs_reevaluation(stored, rule_hash(rule), "Doing")
    assert needs_reevaluation(stored, rule_hash(rule), "Review")  # a human moved the ticket
    assert evaluate_due(smap, [ev("pr_merged", "a")], "Review")[0].apply


def test_permanent_failure_then_a_rule_edit_is_reevaluated() -> None:
    old = load({"pr_merged": {"to": "Done"}}).rules["pr_merged"]
    new = load({"pr_merged": {"to": "Done", "resolution": "Fixed"}}).rules["pr_merged"]
    stored = StoredEvent("failed", "missing_required_fields", rule_hash(old), "Review")
    assert not needs_reevaluation(stored, rule_hash(old), "Review")
    assert needs_reevaluation(stored, rule_hash(new), "Review")


def test_rule_target_equal_to_live_status_applies_whatever_from() -> None:
    smap = load({"pr_merged": {"to": "Done", "from": ["Review"]}})
    result = evaluate_due(smap, [ev("pr_merged", "a")], "Done")[0]
    assert result.apply and result.already_at_target


def test_human_moved_the_ticket_to_the_merge_target() -> None:
    result = evaluate_due(load(CHAIN), [ev("pr_opened"), ev("pr_merged", "a")], "Done")
    assert [(e.event.name, e.skip_reason) for e in result] == [
        ("pr_opened", "caught_up"),
        ("pr_merged", None),
    ]


def test_latest_event_without_a_rule_leaves_the_earlier_rule_to_apply() -> None:
    smap = load({"pr_opened": {"to": "Review"}})
    got = outcomes(smap, [ev("pr_opened"), ev("pr_ready"), ev("pr_merged", "a")], "Doing")
    assert got == {"pr_opened": None, "pr_ready": "no_rule", "pr_merged": "no_rule"}


def test_never_rule_is_not_the_latest_with_a_rule() -> None:
    smap = load({"pr_opened": {"to": "Review"}, "pr_merged": {"to": "Done", "confirm": "never"}})
    got = outcomes(smap, [ev("pr_opened"), ev("pr_merged", "a")], "Doing")
    assert got == {"pr_opened": None, "pr_merged": "never"}


def test_no_rule_at_all_is_no_rule_for_every_event() -> None:
    got = outcomes(load({}), [ev("pr_opened"), ev("started", "k"), ev("stopped")], "X")
    assert got == {"pr_opened": "no_rule", "started": "no_rule", "stopped": "no_rule"}


def test_non_pr_events_are_evaluated_alone() -> None:
    smap = load({"started": STARTED, "agent_failed": {"to": "Blocked"}, "pr_opened": {"to": "R"}})
    got = outcomes(smap, [ev("agent_failed", "a:1"), ev("started", "k"), ev("pr_opened")], "Todo")
    assert got == {"started": None, "pr_opened": None, "agent_failed": None}


def test_started_guard_mismatch() -> None:
    assert outcomes(load({"started": STARTED}), [ev("started", "k")], "Done") == {
        "started": "from_mismatch"
    }


def test_unknown_live_status_never_passes_a_guard() -> None:
    smap = load({"pr_opened": {"to": "R", "from": ["Doing"]}})
    assert outcomes(smap, [ev("pr_opened")], None) == {"pr_opened": "from_mismatch"}
    assert outcomes(load({"pr_opened": {"to": "R"}}), [ev("pr_opened")], None) == {
        "pr_opened": None
    }


def test_unknown_event_name_is_no_rule() -> None:
    assert outcomes(load({}), [ev("bogus")], "X") == {"bogus": "no_rule"}


def test_caught_up_rule_without_from_adds_nothing() -> None:
    smap = load({"pr_opened": {"to": "Review"}, "pr_merged": {"to": "Done", "from": ["Review"]}})
    assert outcomes(smap, [ev("pr_opened"), ev("pr_merged", "a")], "Todo")["pr_merged"] == (
        "from_mismatch"
    )


def test_same_name_events_keep_given_order_latest_wins() -> None:
    smap = load({"pr_merged": {"to": "Done"}})
    result = evaluate_due(smap, [ev("pr_merged", "a"), ev("pr_merged", "b")], "X")
    assert [(e.event.key, e.skip_reason) for e in result] == [("a", "caught_up"), ("b", None)]


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        (None, True),
        (StoredEvent("applied", None, "h", "S"), False),
        (StoredEvent("declined", None, "h", "S"), False),
        (StoredEvent("pending", None, "h", "S"), False),
        (StoredEvent("skipped", "no_rule", None, "S"), False),
        (StoredEvent("skipped", "never", "h", "S"), False),
        (StoredEvent("skipped", "caught_up", "h", "S"), False),
        (StoredEvent("skipped", "item_diverged", "h", "S"), False),
        (StoredEvent("skipped", "from_mismatch", "h", "S"), True),
        (StoredEvent("skipped", "vetoed", "h", "S"), True),
        (StoredEvent("failed", "x", "h", "S"), True),
        (StoredEvent("bogus", None, "h", "S"), False),
    ],
)
def test_reevaluation_when_status_changed(stored: StoredEvent | None, expected: bool) -> None:
    assert needs_reevaluation(stored, "h", "T") is expected


def test_retry_class_is_quiet_when_nothing_changed() -> None:
    stored = StoredEvent("skipped", "vetoed", "h", "S")
    assert not needs_reevaluation(stored, "h", "S")
    assert needs_reevaluation(stored, "h2", "S")


# ----------------------------------------------------------------------------------------------
# Property tests of the catch-up ordering (seeded; no extra dependency)

STATUSES = ["A", "B", "C", "D", "E"]


def random_map(rng: random.Random) -> StatusMap:
    rules: dict[str, Rule] = {}
    for name in PR_EVENT_ORDER:
        if rng.random() < 0.7:
            rules[name] = Rule(
                event=name,
                to=rng.choice(STATUSES),
                from_=tuple(rng.sample(STATUSES, rng.randint(1, 3))),
                confirm=rng.choice(["ask", "auto", "never"]) if rng.random() < 0.3 else "ask",
            )
    return StatusMap(rules)


def random_due(rng: random.Random) -> list[Event]:
    names = [n for n in PR_EVENT_ORDER if rng.random() < 0.6]
    if "pr_merged" in names and "pr_closed_unmerged" in names:
        names.remove("pr_closed_unmerged")
    return [Event(n, "once" if n in ("pr_opened", "pr_ready") else "k") for n in names]


def reachable(caught: list[Rule], live: str) -> set[str]:
    """Forward reference: statuses the ticket may be in after any subset of the caught-up rules
    applied in order."""
    seen = {live}
    for rule in caught:
        assert rule.from_ is not None
        if seen & set(rule.from_):
            seen.add(rule.to)
    return seen


def test_property_catch_up_ordering() -> None:
    rng = random.Random(20261207)
    for _ in range(3000):
        smap = random_map(rng)
        due = random_due(rng)
        live = rng.choice(STATUSES)
        result = evaluate_due(smap, due, live)
        assert [e.event for e in result] == due  # canonical order, one result per event
        active = [i for i, e in enumerate(due) if smap.active(e.name) is not None]
        applied = [e for e in result if e.apply]
        if not active:
            assert not applied
            assert all(e.skip_reason in ("no_rule", "never") for e in result)
            continue
        latest = active[-1]
        for i, e in enumerate(result):
            if i < latest:
                assert e.skip_reason == "caught_up"
            elif i > latest:
                assert e.skip_reason in ("no_rule", "never")
        main = result[latest]
        rule = smap.active(due[latest].name)
        assert rule is not None and rule.from_ is not None
        caught = [r for e in due[:latest] if (r := smap.active(e.name)) is not None]
        expect = live == rule.to or bool(reachable(caught, live) & set(rule.from_))
        assert main.apply is expect
        if not expect:
            assert main.skip_reason == "from_mismatch"
        assert len(applied) <= 1


def test_property_input_order_does_not_matter_across_names() -> None:
    rng = random.Random(7)
    for _ in range(500):
        smap = random_map(rng)
        due = random_due(rng)
        shuffled = due[:]
        rng.shuffle(shuffled)
        live = rng.choice(STATUSES)
        assert evaluate_due(smap, due, live) == evaluate_due(smap, shuffled, live)


def test_property_guard_matches_forward_reachability() -> None:
    rng = random.Random(99)
    for _ in range(2000):
        caught = [
            Rule("pr_opened", rng.choice(STATUSES), tuple(rng.sample(STATUSES, 2)), "ask")
            for _ in range(rng.randint(0, 4))
        ]
        rule = Rule("pr_merged", "E", tuple(rng.sample(STATUSES, 2)), "ask")
        live = rng.choice(STATUSES)
        assert guard_passes(rule, caught, live) is bool(
            reachable(caught, live) & set(rule.from_ or ())
        )
