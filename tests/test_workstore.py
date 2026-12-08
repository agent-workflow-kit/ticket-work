"""The writers of the work item, pending and event rows (``workstore``)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest

from tests.storefix import add_item
from ticket_work import workstore
from ticket_work.statedir import StateError
from ticket_work.store import Store

WORK_ID = "s:K-1"


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    with Store.open("w", state_dir=tmp_path / "state") as opened:
        add_item(opened, WORK_ID)
        yield opened


def insert(store: Store, action: str = "start", work_id: str = WORK_ID) -> str:
    with store.transaction() as conn:
        return workstore.insert_pending(
            conn,
            work_id,
            action=action,
            actor="human:t",
            summary="s",
            expires_in=timedelta(hours=1),
            plan_sha256={},
            launch_sha256=None,
            details={"k": 1},
        )


def test_a_write_outside_a_transaction_is_refused(store: Store) -> None:
    for call in (
        lambda: workstore.update_item(store.conn, WORK_ID, title="x"),
        lambda: workstore.clear_attention_reasons(store.conn, WORK_ID, ["a"]),
        lambda: workstore.record_event(store.conn, WORK_ID, "e", "k", outcome="applied"),
        lambda: workstore.update_pending(store.conn, "pd-aaaaaaaa", status="open"),
    ):
        with pytest.raises(StateError) as caught:
            call()
        assert caught.value.reason == "no_transaction"


def test_an_unknown_column_is_a_programming_error(store: Store) -> None:
    with store.transaction() as conn:
        with pytest.raises(ValueError, match="unknown work item column"):
            workstore.update_item(conn, WORK_ID, nope=1)
        with pytest.raises(ValueError, match="unknown work item column"):
            workstore.create_item(conn, "s:K-2", site="s", key="K-2", store_id="q" * 26, nope=1)
        with pytest.raises(ValueError, match="unknown pending column"):
            workstore.update_pending(conn, "pd-aaaaaaaa", nope=1)


def test_updating_an_item_that_does_not_exist_is_an_invalid_state(store: Store) -> None:
    with store.transaction() as conn, pytest.raises(StateError) as caught:
        workstore.update_item(conn, "s:MISSING-1", title="x")
    assert caught.value.reason == "state_invalid"


def test_an_update_sets_the_columns_and_moves_updated(store: Store) -> None:
    with store.transaction() as conn:
        workstore.update_item(conn, WORK_ID, title="new", steps=[{"step": "assign"}])
    row = workstore.load_item(store.conn, WORK_ID)
    assert row is not None and row["title"] == "new"
    assert json.loads(row["steps"]) == [{"step": "assign"}] and row["updated"] != "x"


def attention(*reasons: str) -> str:
    return json.dumps(
        [{"reason": r, "detail": None, "since": "2026-12-01T00:00:00Z"} for r in reasons]
    )


def test_clearing_attention_reasons_keeps_the_others(store: Store) -> None:
    store.conn.execute(
        "UPDATE work_items SET attention = ? WHERE id = ?",
        (attention("restore_failed", "agent_blocked", "job_failed"), WORK_ID),
    )
    with store.transaction() as conn:
        workstore.clear_attention_reasons(conn, WORK_ID, ("restore_failed", "job_failed"))
    row = workstore.load_item(store.conn, WORK_ID)
    assert row is not None
    assert [a["reason"] for a in json.loads(row["attention"])] == ["agent_blocked"]


def test_clearing_nothing_leaves_the_stored_text_alone(store: Store) -> None:
    text = attention("agent_blocked")
    store.conn.execute("UPDATE work_items SET attention = ? WHERE id = ?", (text, WORK_ID))
    with store.transaction() as conn:
        workstore.clear_attention_reasons(conn, WORK_ID, ("job_failed",))
        workstore.clear_attention_reasons(conn, "s:MISSING-1", ("job_failed",))  # no row: no-op
    row = workstore.load_item(store.conn, WORK_ID)
    assert row is not None and row["attention"] == text


def test_a_stored_attention_that_is_not_a_list_is_a_corrupt_state(store: Store) -> None:
    # the column only holds valid JSON (a CHECK): the corrupt value is JSON of the wrong shape
    stored = '{"reason": "a"}'
    store.conn.execute("UPDATE work_items SET attention = ? WHERE id = ?", (stored, WORK_ID))
    with store.transaction() as conn, pytest.raises(StateError) as caught:
        workstore.clear_attention_reasons(conn, WORK_ID, ("a",))
    assert caught.value.reason == "state_corrupt"


def test_an_event_is_recorded_once_per_key(store: Store) -> None:
    with store.transaction() as conn:
        first = workstore.record_event(conn, WORK_ID, "started", "k1", outcome="applied")
        again = workstore.record_event(conn, WORK_ID, "started", "k1", outcome="applied")
        other = workstore.record_event(conn, WORK_ID, "started", "k2", outcome="applied")
    assert (first, again, other) == (True, False, True)
    assert store.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 2


def test_open_pending_ids_can_be_filtered_by_action(store: Store) -> None:
    start = insert(store, "start")
    other = insert(store, "confirm_x")
    assert set(workstore.open_pending_ids(store.conn, WORK_ID)) == {start, other}
    assert workstore.open_pending_ids(store.conn, WORK_ID, "start") == [start]
    assert workstore.open_pending_ids(store.conn, WORK_ID, "nothing") == []
    assert workstore.open_pending_ids(store.conn, "s:MISSING-1") == []


def test_the_details_of_a_missing_pending_record_are_empty(store: Store) -> None:
    pending_id = insert(store)
    assert workstore.pending_details(store.conn, pending_id) == {"k": 1}
    assert workstore.pending_details(store.conn, "pd-zzzzzzzz") == {}


def test_a_pending_update_stores_json_columns_as_json(store: Store) -> None:
    pending_id = insert(store)
    with store.transaction() as conn:
        workstore.update_pending(conn, pending_id, details={"a": [1]}, status="confirmed")
    assert workstore.pending_details(store.conn, pending_id) == {"a": [1]}
    assert workstore.open_pending_ids(store.conn, WORK_ID) == []


def test_the_open_pending_count_ignores_closed_records_and_other_actions(store: Store) -> None:
    open_start = insert(store, "start")
    insert(store, "other")
    closed = insert(store, "start")
    with store.transaction() as conn:
        workstore.update_pending(conn, closed, status="rejected")
    assert workstore.count_open_pending(store.conn, "start") == 1
    assert workstore.count_open_pending(store.conn, "other") == 1
    assert workstore.count_open_pending(store.conn, "nothing") == 0
    assert open_start
