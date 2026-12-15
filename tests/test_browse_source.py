"""``browse`` reads the rows through the read path of ``list`` and writes nothing."""

from __future__ import annotations

import json

import pytest

from tests.storefix import add_finished, add_item, open_store, run, setup_environment, state_path
from tests.test_readside import ids, seed_mixed
from ticket_work import query
from ticket_work.browse import source
from ticket_work.store import Store


class Context:
    def open_store_if_exists(self) -> Store | None:
        return open_store() if state_path().exists() else None


@pytest.fixture(autouse=True)
def environment(monkeypatch: pytest.MonkeyPatch) -> None:
    setup_environment(monkeypatch)


def test_no_store_gives_no_rows_and_creates_nothing() -> None:
    assert source.read_rows(Context(), None) == []
    assert not state_path().exists()


def test_rows_equal_the_list_command(capsys: pytest.CaptureFixture[str]) -> None:
    seed_mixed()
    for text, all_items in [(None, False), ("phase = 'working'", False), (None, True)]:
        parsed = None if text is None else query.parse(text)
        rows = source.read_rows(Context(), parsed, all_items=all_items)
        argv = ["list"] + (["--query", text] if text else []) + (["--all"] if all_items else [])
        code, out, _ = run(capsys, *argv)
        assert code == 0
        assert [r["id"] for r in rows] == ids(out)
        assert json.loads(json.dumps(rows))  # plain data


def test_the_retention_rule_hides_old_finished_items_until_all() -> None:
    with open_store() as store:
        add_item(store, "s:K-1")
        add_finished(store, "s:K-2", updated="2020-01-01T00:00:00Z")
    shown = [r["id"] for r in source.read_rows(Context(), None)]
    everything = [r["id"] for r in source.read_rows(Context(), None, all_items=True)]
    assert "s:K-2" not in shown and "s:K-2" in everything


def test_a_query_that_costs_too_much_raises() -> None:
    with open_store() as store:
        add_item(store, "s:K-1", title="a" * 1000)
    heavy = query.parse(" OR ".join(["title LIKE '%aaaaaaaab'"] * 37))
    with pytest.raises(query.QueryError) as caught:
        source.read_rows(Context(), heavy)
    assert caught.value.reason == "too_expensive"


# --- the snapshot: rows, the counts of an empty result, and --focus ------------------------------


def test_the_snapshot_rows_equal_read_rows_and_counts_are_not_needed_when_rows_exist() -> None:
    seed_mixed()
    snapshot = source.read_snapshot(Context(), None)
    assert snapshot.rows == source.read_rows(Context(), None)
    assert snapshot.focus is None


def test_an_empty_store_is_told_apart_from_an_empty_result() -> None:
    nothing = source.read_snapshot(Context(), None)  # no state.db at all
    assert (nothing.rows, nothing.total) == ([], 0)
    assert not state_path().exists()
    with open_store():
        pass
    empty = source.read_snapshot(Context(), None)  # a database with no item
    assert (empty.rows, empty.total, empty.hidden_by_age, empty.hidden_by_query) == ([], 0, 0, 0)


def test_the_counts_of_an_empty_result_split_the_age_rule_and_the_query() -> None:
    with open_store() as store:
        add_item(store, "s:K-1", phase="working")
        add_item(store, "s:K-2", phase="working")
        add_finished(store, "s:K-3", "merged")
        add_finished(store, "s:K-4", "stopped")
        add_finished(store, "s:K-5", "failed", attention="[]")
    snapshot = source.read_snapshot(Context(), query.parse("phase = 'nothing'"))
    assert snapshot.rows == []
    assert snapshot.total == 5
    assert snapshot.hidden_by_age == 3  # finished more than 24 hours ago
    assert snapshot.hidden_by_query == 2  # the two working items the query rejects
    all_items = source.read_snapshot(Context(), query.parse("phase = 'nothing'"), all_items=True)
    assert (all_items.total, all_items.hidden_by_age, all_items.hidden_by_query) == (5, 0, 5)


def test_the_age_rule_alone_can_empty_the_list() -> None:
    with open_store() as store:
        add_finished(store, "s:K-1", "merged")
    snapshot = source.read_snapshot(Context(), None)
    assert (snapshot.rows, snapshot.total) == ([], 1)
    assert (snapshot.hidden_by_age, snapshot.hidden_by_query) == (1, 0)


@pytest.mark.parametrize(
    ("typed", "kind", "found"),
    [
        ("K-1", "found", "s:K-1"),
        ("s:K-1", "found", "s:K-1"),
        ("k-1", "found", "s:K-1"),
        ("K-99", "none", None),
        ("other:K-1", "none", None),
        ("K-2", "ambiguous", None),
    ],
)
def test_focus_is_resolved_against_the_store_only(typed: str, kind: str, found: str | None) -> None:
    with open_store() as store:
        add_item(store, "s:K-1")
        add_item(store, "s:K-2")
        add_item(store, "t:K-2")
    focus = source.read_snapshot(Context(), None, focus=typed).focus
    assert focus is not None and focus.kind == kind and focus.work_id == found
    if kind == "ambiguous":
        assert focus.candidates == ("s:K-2", "t:K-2")


def test_a_focus_on_an_item_the_list_hides_is_still_found() -> None:
    with open_store() as store:
        add_item(store, "s:K-1")
        add_finished(store, "s:K-2", "merged")
    snapshot = source.read_snapshot(Context(), None, focus="K-2")
    assert [r["id"] for r in snapshot.rows] == ["s:K-1"]
    assert snapshot.focus is not None and snapshot.focus.work_id == "s:K-2"


def test_a_focus_without_a_store_is_none_and_creates_nothing() -> None:
    focus = source.read_snapshot(Context(), None, focus="K-1").focus
    assert focus is not None and focus.kind == "none"
    assert not state_path().exists()


# --- the detail: the object ``show`` prints ------------------------------------------------------


def test_the_detail_is_the_show_object(capsys: pytest.CaptureFixture[str]) -> None:
    from tests.test_readside import seed_show

    seed_show()
    detail = source.read_detail(Context(), "s:K-1")
    code, out, _ = run(capsys, "show", "s:K-1")
    assert code == 0 and detail == out
    assert json.loads(json.dumps(detail))


def test_a_vanished_item_has_no_detail_and_no_store_has_none() -> None:
    assert source.read_detail(Context(), "s:K-1") is None
    assert not state_path().exists()
    with open_store() as store:
        add_item(store, "s:K-1")
    assert source.read_detail(Context(), "s:K-9") is None


# --- the universe the screen evaluates its own query over (stage 5) ------------------------------


def seed_ages() -> None:
    with open_store() as store:
        add_item(store, "s:K-1", phase="working")
        add_item(store, "s:K-2", phase="in_review")
        add_finished(store, "s:K-3", "merged")
        add_finished(store, "s:K-4", "stopped")


def test_the_snapshot_carries_the_universe_before_the_query_and_the_aged_out_count() -> None:
    seed_ages()
    parsed = query.parse("phase = 'working'")
    snapshot = source.read_snapshot(Context(), parsed)
    assert [r["id"] for r in snapshot.rows] == ["s:K-1"]
    assert snapshot.universe == source.read_rows(Context(), None)
    assert {r["id"] for r in snapshot.universe or []} == {"s:K-1", "s:K-2"}
    assert snapshot.aged_out == 2
    assert snapshot.rows == source.read_rows(Context(), parsed)  # the same rows ``list`` shows


def test_all_items_puts_the_finished_items_in_the_universe_and_nothing_is_aged_out() -> None:
    seed_ages()
    snapshot = source.read_snapshot(Context(), None, all_items=True)
    assert {r["id"] for r in snapshot.universe or []} == {"s:K-1", "s:K-2", "s:K-3", "s:K-4"}
    assert snapshot.aged_out == 0
    assert snapshot.rows == snapshot.universe


def test_the_universe_of_a_missing_store_is_empty() -> None:
    snapshot = source.read_snapshot(Context(), None)
    assert snapshot.universe == [] and snapshot.aged_out == 0


def test_a_query_that_costs_too_much_still_raises_from_the_snapshot() -> None:
    seed_ages()
    heavy = query.parse(" OR ".join(["title LIKE '%aaaaaaaab'"] * 37))
    with open_store() as store:
        store.conn.execute("UPDATE work_items SET title = ?", ("a" * 600,))
    with pytest.raises(query.QueryError) as caught:
        source.read_snapshot(Context(), heavy)
    assert caught.value.reason == "too_expensive"
    assert source.read_snapshot(Context(), None).universe  # the screen's own read has no query


def test_count_hidden_by_age_equals_what_list_hides() -> None:
    from ticket_work import readside

    seed_ages()
    with open_store() as store:
        everything = len(readside.list_summaries(store, None, all_items=True))
        visible = len(readside.list_summaries(store, None))
        assert readside.count_hidden_by_age(store) == everything - visible == 2


def test_settings_start_with_the_age_rule_on() -> None:
    assert source.Settings().all_items is False


def test_the_age_count_asks_for_attention_only_of_finished_items(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ticket_work import readside

    seed_ages()
    asked: list[str] = []
    real = readside._attention

    def spy(conn: object, work_id: str) -> object:
        asked.append(work_id)
        return real(conn, work_id)  # type: ignore[arg-type]

    monkeypatch.setattr(readside, "_attention", spy)
    with open_store() as store:
        phases = {r[0]: r[1] for r in store.conn.execute("SELECT id, phase FROM work_items")}
        assert readside.count_hidden_by_age(store) == 2
    assert asked and all(phases[i] in readside.FINISHED for i in asked)
    assert any(p not in readside.FINISHED for p in phases.values())  # the guard has teeth


def test_a_read_without_a_query_evaluates_none_over_the_universe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_ages()

    def refuse(*args: object, **kw: object) -> object:
        raise AssertionError("the query engine ran with no query")

    monkeypatch.setattr(source.panel, "select_rows", refuse)
    snapshot = source.read_snapshot(Context(), None)
    assert snapshot.rows == snapshot.universe and snapshot.rows
