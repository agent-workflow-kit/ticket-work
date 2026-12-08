"""Status map rule loading and event evaluation (docs/interface.md, Status map)."""

from __future__ import annotations

import random
from pathlib import Path
from typing import Any

import pytest

from ticket_work.config import ConfigError, load_config, started_confirm_problem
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
        ({"pr_opened": {"to": "X", "comment": 1}}, "boards.main.status_map.pr_opened.comment"),
        ({"pr_opened": {"to": "X", "comment": 0}}, "boards.main.status_map.pr_opened.comment"),
        (
            {"pr_opened": {"to": "X", "resolution": "r" * 129}},
            "boards.main.status_map.pr_opened.resolution",
        ),
        (
            {"pr_opened": {"to": "X", "from": ["A", "x" * 65]}},
            "boards.main.status_map.pr_opened.from[1]",
        ),
        ({"started": {**STARTED, "sprint": "later"}}, "boards.main.status_map.started.sprint"),
        ({"started": {**STARTED, "sprint": 0}}, "boards.main.status_map.started.sprint"),
        ({"started": {**STARTED, "sprint": True}}, "boards.main.status_map.started.sprint"),
    ],
)
def test_bad_shape_fails_at_load_naming_the_key(raw: Any, key: str) -> None:
    bad(raw, key)


def test_length_boundaries_are_accepted() -> None:
    smap = load(
        {
            "pr_opened": {
                "to": "t" * 64,
                "from": [f"s{i}" for i in range(32)],
                "resolution": "r" * 128,
            },
            "started": {**STARTED, "sprint": 1},
        }
    )
    assert len(smap.rules["pr_opened"].to) == 64
    assert len(smap.rules["pr_opened"].from_ or ()) == 32
    assert len(smap.rules["pr_opened"].resolution or "") == 128
    assert smap.rules["started"].sprint == 1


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


def test_rule_hash_ignores_the_order_of_from() -> None:
    a = load({"pr_opened": {"to": "X", "from": ["A", "B"]}}).rules["pr_opened"]
    b = load({"pr_opened": {"to": "X", "from": ["B", "A"]}}).rules["pr_opened"]
    assert rule_hash(a) == rule_hash(b)


def test_rule_hash_covers_the_sprint() -> None:
    a = load({"started": {**STARTED, "sprint": "open"}}).rules["started"]
    b = load({"started": {**STARTED, "sprint": "next"}}).rules["started"]
    assert rule_hash(a) != rule_hash(b)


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
    # a rule without from is not applied while the live status is unreadable either
    no_from = load({"pr_opened": {"to": "R"}})
    for live in (None, "", 5):
        assert outcomes(no_from, [ev("pr_opened")], live) == {  # type: ignore[arg-type]
            "pr_opened": "from_mismatch"
        }
    assert outcomes(no_from, [ev("pr_opened")], "Doing") == {"pr_opened": None}


def test_unknown_event_name_is_no_rule() -> None:
    assert outcomes(load({}), [ev("bogus")], "X") == {"bogus": "no_rule"}


def test_unknown_event_name_sorts_after_the_known_ones() -> None:
    result = evaluate_due(load({}), [ev("bogus"), ev("pr_opened")], "X")
    assert [e.event.name for e in result] == ["pr_opened", "bogus"]


def test_caught_up_rule_without_from_adds_nothing() -> None:
    smap = load({"pr_opened": {"to": "Review"}, "pr_merged": {"to": "Done", "from": ["Review"]}})
    assert outcomes(smap, [ev("pr_opened"), ev("pr_merged", "a")], "Todo")["pr_merged"] == (
        "from_mismatch"
    )


def test_non_pr_event_is_evaluated_alone_not_through_the_pr_chain() -> None:
    smap = load(
        {
            "pr_opened": {"to": "Review", "from": ["Doing"]},
            "pr_merged": {"to": "Done", "from": ["Review"]},
            "agent_failed": {"to": "Blocked", "from": ["Review"]},
        }
    )
    due = [ev("pr_opened"), ev("pr_merged", "a"), ev("agent_failed", "a:1")]
    got = outcomes(smap, due, "Doing")
    assert got == {"pr_opened": "caught_up", "pr_merged": None, "agent_failed": "from_mismatch"}


def test_caller_passes_the_applied_later_event_to_make_the_earlier_one_caught_up() -> None:
    """The documented contract: a stale pr_opened evaluated alone would apply again, so the
    caller passes the live, already applied pr_merged with it."""
    smap = load(CHAIN)
    assert outcomes(smap, [ev("pr_opened")], "Doing")["pr_opened"] is None
    both = outcomes(smap, [ev("pr_opened"), ev("pr_merged", "a")], "Doing")
    assert both["pr_opened"] == "caught_up"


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


ALL_EVENTS = ("started", *PR_EVENT_ORDER, "agent_blocked", "agent_failed", "stopped")


def random_map(rng: random.Random) -> StatusMap:
    rules: dict[str, Rule] = {}
    for name in ALL_EVENTS:
        if rng.random() < 0.7:
            rules[name] = Rule(
                event=name,
                to=rng.choice(STATUSES),
                from_=None
                if name != "started" and rng.random() < 0.3
                else tuple(rng.sample(STATUSES, rng.randint(1, 3))),
                confirm=rng.choice(["ask", "auto", "never"]) if rng.random() < 0.3 else "ask",
            )
    return StatusMap(rules)


def random_due(rng: random.Random) -> list[Event]:
    """Due events in canonical order: same-name events carry distinct keys."""
    due: list[Event] = []
    for name in ALL_EVENTS:
        if rng.random() < 0.6:
            for k in range(rng.choice([1, 1, 2])):
                due.append(Event(name, f"{name}-{k}"))
    if any(e.name == "pr_merged" for e in due):
        due = [e for e in due if e.name != "pr_closed_unmerged"]
    return due


def reachable(caught: list[Rule], live: str) -> set[str]:
    """Forward reference: statuses the ticket may be in after any subset of the caught-up rules
    applied in order. A rule without from adds nothing."""
    seen = {live}
    for rule in caught:
        if rule.from_ is not None and seen & set(rule.from_):
            seen.add(rule.to)
    return seen


def test_property_catch_up_ordering() -> None:
    rng = random.Random(20261207)
    for _ in range(4000):
        smap = random_map(rng)
        due = random_due(rng)
        live = rng.choice([*STATUSES, None])
        result = evaluate_due(smap, due, live)
        assert [e.event for e in result] == due  # canonical order, one result per event
        pr_idx = [i for i, e in enumerate(due) if e.name in PR_EVENT_ORDER]
        active = [i for i in pr_idx if smap.active(due[i].name) is not None]
        latest = active[-1] if active else None
        caught: list[Rule] = []
        applied = 0
        for i, e in enumerate(result):
            rule = smap.active(due[i].name)
            if due[i].name in PR_EVENT_ORDER and latest is not None and i < latest:
                assert e.skip_reason == "caught_up"
                if rule is not None:
                    caught.append(rule)
                continue
            if rule is None or (due[i].name in PR_EVENT_ORDER and latest is None):
                assert e.skip_reason in ("no_rule", "never")
                continue
            if due[i].name in PR_EVENT_ORDER and i > latest:  # type: ignore[operator]
                raise AssertionError("an event after the latest active one has no rule")
            chain = caught if due[i].name in PR_EVENT_ORDER else []
            if not isinstance(live, str):
                expect = False
            elif live == rule.to or rule.from_ is None:
                expect = True
            else:
                expect = bool(reachable(chain, live) & set(rule.from_))
            assert e.apply is expect
            if not expect:
                assert e.skip_reason == "from_mismatch"
            applied += e.apply
        pr_applied = [e for e in result if e.apply and e.event.name in PR_EVENT_ORDER]
        assert len(pr_applied) <= 1


def test_property_input_order_does_not_matter_across_names() -> None:
    rng = random.Random(7)
    for _ in range(500):
        smap = random_map(rng)
        due = random_due(rng)
        groups: dict[str, list[Event]] = {}
        for e in due:
            groups.setdefault(e.name, []).append(e)
        order = list(groups)
        rng.shuffle(order)  # across names only: same-name events keep their order
        shuffled = [e for n in order for e in groups[n]]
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


OWN_NEVER = "must be ask or auto for started"
INHERITED_NEVER = "must be ask or auto for started (it is unset and defaults.confirm is never)"


@pytest.mark.parametrize(
    ("rule", "default", "want"),
    [
        ({"confirm": "never"}, "ask", OWN_NEVER),
        ({"confirm": "never"}, "never", OWN_NEVER),
        ({}, "never", INHERITED_NEVER),
        ({"confirm": "auto"}, "never", None),
        ({}, "ask", None),
    ],
)
def test_started_confirm_problem_texts(
    rule: dict[str, Any], default: str, want: str | None
) -> None:
    assert started_confirm_problem(rule, default) == want


def test_inherited_never_has_the_same_text_in_the_config_and_statusmap_loaders(
    tmp_path: Path,
) -> None:
    path = tmp_path / "c.yaml"
    path.write_text(
        "defaults: {confirm: never}\nboards:\n  main:\n    site: s1\n    repos:\n"
        "      - {match: {}, repo: r, base: b}\n"
        "    status_map:\n      started: {to: A, from: [B]}\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError) as from_config:
        load_config(path)
    with pytest.raises(ConfigError) as from_map:
        load({"started": {"to": "A", "from": ["B"]}}, "never")
    key = "boards.main.status_map.started.confirm"
    assert from_config.value.errors == [{"key": key, "message": INHERITED_NEVER}]
    assert from_map.value.errors == [{"key": key, "message": INHERITED_NEVER}]


def test_explicit_never_is_refused_by_both_loaders(tmp_path: Path) -> None:
    path = tmp_path / "c.yaml"
    path.write_text(
        "boards:\n  main:\n    site: s1\n    repos:\n      - {match: {}, repo: r, base: b}\n"
        "    status_map:\n      started: {to: A, from: [B], confirm: never}\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError) as from_config:
        load_config(path)  # the schema refuses it first, with its own wording
    with pytest.raises(ConfigError) as from_map:
        load({"started": {"to": "A", "from": ["B"], "confirm": "never"}})
    key = "boards.main.status_map.started.confirm"
    assert from_config.value.key == key
    assert from_map.value.errors == [{"key": key, "message": OWN_NEVER}]
