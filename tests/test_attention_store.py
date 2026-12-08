"""The attention writers: idempotence, ordering, hooks, rollback, leases, hostile input."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.helpers import validate_against
from ticket_work import attention_store as ast
from ticket_work import outbox
from ticket_work.attention import AttentionError, Hold, Trigger
from ticket_work.statedir import StateError
from ticket_work.store import Store

WID = "main:PROJ-1"
T1, T2, T3 = "2026-01-01T00:00:01Z", "2026-01-01T00:00:02Z", "2026-01-01T00:00:03Z"
ACTOR = "auto:test"


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    with Store.open("h", state_dir=tmp_path / "state") as opened:
        yield opened


def add_item(store: Store, work_id: str = WID, phase: str = "working", **cols: Any) -> None:
    values = {
        "id": work_id,
        "site": "main",
        "key": work_id.split(":")[1],
        "board": "main",
        "repo": "github.com/example/widgets",
        "phase": phase,
        "created": T1,
        "updated": T1,
        **cols,
    }
    names = ",".join(values)
    marks = ",".join("?" * len(values))
    with store.transaction() as conn:
        conn.execute(f"INSERT INTO work_items({names}) VALUES ({marks})", tuple(values.values()))


@pytest.fixture
def item(store: Store) -> Store:
    add_item(store)
    return store


def entries(store: Store, work_id: str = WID) -> list[tuple[str, Any, str]]:
    raw = store.conn.execute("SELECT attention FROM work_items WHERE id = ?", (work_id,)).fetchone()
    return [(e["reason"], e["detail"], e["since"]) for e in json.loads(raw[0])]


def events(store: Store) -> list[dict[str, Any]]:
    return [json.loads(r[0]) for r in store.conn.execute("SELECT payload FROM outbox ORDER BY seq")]


def put(store: Store, reason: str, detail: object = None, now: str = T1, wid: str = WID) -> str:
    with store.transaction() as conn:
        return ast.set_attention(conn, wid, reason, detail, actor=ACTOR, now=now)


def test_set_stores_entry_and_fires_one_valid_hook(item: Store) -> None:
    assert put(item, "pr_idle") == ast.ADDED
    assert entries(item) == [("pr_idle", None, T1)]
    (payload,) = events(item)
    validate_against("hooks/post-attention.json", payload)
    assert payload["reason"] == "pr_idle"
    assert payload["dedupe_key"] == f"{WID}:pr_idle"
    assert payload["actor"] == ACTOR and payload["phase"] == "working"


def test_set_is_idempotent(item: Store) -> None:
    put(item, "job_failed", "job_missing", T1)
    assert put(item, "job_failed", {"code": "job_missing"}, T2) == ast.UNCHANGED
    assert entries(item) == [("job_failed", {"code": "job_missing"}, T1)]
    assert len(events(item)) == 1


def test_detail_change_keeps_since_and_fires_nothing(item: Store) -> None:
    put(item, "agent_failed", {"code": "failed"}, T1)
    assert put(item, "agent_failed", {"code": "lost"}, T2) == ast.UPDATED
    assert entries(item) == [("agent_failed", {"code": "lost"}, T1)]
    assert len(events(item)) == 1


def test_set_again_after_clear_fires_again_with_new_since(item: Store) -> None:
    put(item, "pr_idle", None, T1)
    with item.transaction() as conn:
        assert ast.clear_attention(conn, WID, "pr_idle", now=T2)
    assert put(item, "pr_idle", None, T3) == ast.ADDED
    assert entries(item) == [("pr_idle", None, T3)]
    assert len(events(item)) == 2


def test_candidate_link_fires_for_every_added_pr_id(item: Store) -> None:
    put(item, "candidate_link", {"pr_ids": ["a"]}, T1)
    assert len(events(item)) == 1
    assert put(item, "candidate_link", {"pr_ids": ["a", "b", "c"]}, T2) == ast.UPDATED
    assert len(events(item)) == 3  # b and c added
    put(item, "candidate_link", {"pr_ids": ["b", "c"]}, T3)  # a removed: nothing fires
    assert len(events(item)) == 3
    assert entries(item) == [("candidate_link", {"pr_ids": ["b", "c"]}, T1)]


def test_clear_is_idempotent_and_leaves_others(item: Store) -> None:
    put(item, "pr_idle", None, T1)
    put(item, "sync_failed", {"step": "jobs", "code": "x"}, T2)
    with item.transaction() as conn:
        assert ast.clear_attention(conn, WID, "pr_idle") is True
        assert ast.clear_attention(conn, WID, "pr_idle") is False
    assert [e[0] for e in entries(item)] == ["sync_failed"]


def test_order_is_by_since_then_reason_table(item: Store) -> None:
    put(item, "sync_failed", None, T2)
    put(item, "pr_idle", None, T2)
    put(item, "restore_failed", {"code": "step_failed"}, T3)
    put(item, "agent_failed", None, T1)
    assert [e[0] for e in entries(item)] == [
        "agent_failed",
        "pr_idle",
        "sync_failed",
        "restore_failed",
    ]


def test_active_only_reasons_are_not_set_outside_active(store: Store) -> None:
    for n, phase in enumerate(("merged", "stopped", "failed", "applying")):
        wid = f"main:P-{n + 10}"
        add_item(store, wid, phase)
        assert put(store, "ticket_diverged", None, wid=wid) == ast.SKIPPED
        assert put(store, "claim_lost", None, wid=wid) == ast.SKIPPED
        assert put(store, "pr_idle", None, wid=wid) == ast.ADDED
        assert [e[0] for e in entries(store, wid)] == ["pr_idle"]
    assert len(events(store)) == 4  # skipped ones fired nothing


def test_unknown_reason_and_bad_detail_write_nothing(item: Store) -> None:
    with pytest.raises(AttentionError):
        put(item, "made_up")
    with pytest.raises(AttentionError):
        put(item, "rule_failed", None)
    with pytest.raises(AttentionError):
        ast_clear(item, "made_up")
    assert entries(item) == [] and events(item) == []


def ast_clear(store: Store, reason: str) -> None:
    with store.transaction() as conn:
        ast.clear_attention(conn, WID, reason)


def test_no_such_item(store: Store) -> None:
    with pytest.raises(AttentionError) as info:
        put(store, "pr_idle", wid="main:NOPE-1")
    assert info.value.code == "no_such_item"


def test_writers_refuse_to_run_outside_a_transaction(item: Store) -> None:
    with pytest.raises(AttentionError):
        ast.set_attention(item.conn, WID, "pr_idle", None, actor=ACTOR)
    with pytest.raises(AttentionError):
        ast.clear_attention(item.conn, WID, "pr_idle")
    with pytest.raises(AttentionError):
        ast.clear_on(item.conn, WID, Trigger.STOP_ACTIVE)
    with pytest.raises(AttentionError):
        ast.reconcile(item.conn, WID, {}, actor=ACTOR)


def test_hostile_detail_is_sanitized_before_it_reaches_the_store(item: Store) -> None:
    hostile = "x\x1b]0;pwn\x07‮'; DROP TABLE work_items;--" + "y" * 10000
    put(item, "job_failed", hostile)
    ((_, detail, _),) = entries(item)
    raw = item.conn.execute("SELECT attention FROM work_items").fetchone()[0]
    assert len(detail["code"]) <= 128
    assert "\x1b" not in raw and "\\u001b" not in raw and "‮" not in raw
    assert item.conn.execute("SELECT COUNT(*) FROM work_items").fetchone()[0] == 1


def test_updated_time_moves_only_on_a_change(item: Store) -> None:
    put(item, "pr_idle", None, T2)
    put(item, "pr_idle", None, T3)
    assert item.conn.execute("SELECT updated FROM work_items").fetchone()[0] == T2


# --- crash and lease behavior -------------------------------------------------------------------


def test_a_failure_after_the_write_rolls_everything_back(
    item: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args: object, **kwargs: object) -> str:
        raise RuntimeError("crash")

    monkeypatch.setattr(outbox, "enqueue", boom)
    with pytest.raises(RuntimeError):
        put(item, "pr_idle")
    assert entries(item) == []
    assert item.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0


def test_a_failure_in_the_caller_after_the_writer_rolls_back(item: Store) -> None:
    with pytest.raises(RuntimeError):
        with item.transaction() as conn:
            ast.set_attention(conn, WID, "pr_idle", None, actor=ACTOR, now=T1)
            raise RuntimeError("crash")
    assert entries(item) == [] and events(item) == []


def test_item_without_a_repository_is_an_attention_error_and_writes_nothing(store: Store) -> None:
    add_item(store, "main:NOREPO-1", repo=None)
    with pytest.raises(AttentionError) as info:
        put(store, "pr_idle", wid="main:NOREPO-1")
    assert info.value.code == "no_repo"
    assert entries(store, "main:NOREPO-1") == []
    assert events(store) == []


def test_item_without_a_board_is_an_attention_error_and_writes_nothing(store: Store) -> None:
    add_item(store, "main:NOBOARD-1", board=None)
    with pytest.raises(AttentionError) as info:
        put(store, "pr_idle", wid="main:NOBOARD-1")
    assert info.value.code == "no_board"
    assert entries(store, "main:NOBOARD-1") == []


def test_reconcile_on_a_repo_less_item_refuses_a_set_but_not_a_clear(store: Store) -> None:
    wid = "main:NOREPO-2"
    add_item(
        store,
        wid,
        repo=None,
        attention=json.dumps([{"reason": "pr_idle", "detail": None, "since": T1}]),
    )
    with store.transaction() as conn:  # clear-only change: no hook needed
        assert ast.reconcile(conn, wid, {"pr_idle": None}, actor=ACTOR, now=T2) == {
            "pr_idle": "cleared"
        }
    add_item(store, "main:NOREPO-3", repo=None)
    with pytest.raises(AttentionError) as info:
        with store.transaction() as conn:
            ast.reconcile(
                conn,
                "main:NOREPO-3",
                {"restore_failed": Hold({"code": "step_failed"}), "pr_idle": Hold()},
                actor=ACTOR,
                now=T2,
            )
    assert info.value.code == "no_repo"
    assert entries(store, "main:NOREPO-3") == []


def test_long_id_lists_do_not_block_a_reconcile(item: Store) -> None:
    ids = [f"p{i:03d}" for i in range(70)]
    with item.transaction() as conn:
        changed = ast.reconcile(conn, WID, {"candidate_link": Hold({"pr_ids": ids})}, actor=ACTOR)
    assert changed == {"candidate_link": "added"}
    ((_, detail, _),) = entries(item)
    assert detail == {"pr_ids": ids[:64]}
    assert len(events(item)) == 64


class LostLease:
    def verify(self, conn: sqlite3.Connection) -> None:
        raise StateError("lease_lost", "the lease was taken over")


def test_a_lost_lease_stops_the_write(item: Store) -> None:
    with pytest.raises(StateError):
        with item.transaction(LostLease()) as conn:
            ast.set_attention(conn, WID, "pr_idle", None, actor=ACTOR)
    assert entries(item) == []


def test_corrupt_stored_value_is_a_state_error(item: Store) -> None:
    for bad in ('{"a":1}', "[1]", '[{"reason":"x"}]', '[{"reason":"x","since":"t","detail":3}]'):
        item.conn.execute("UPDATE work_items SET attention = ?", (bad,))
        with pytest.raises(StateError):
            put(item, "pr_idle")


# --- clear triggers and reconcile ---------------------------------------------------------------


@pytest.mark.parametrize("trigger", list(Trigger))
def test_clear_on_clears_exactly_the_table_row(item: Store, trigger: Trigger) -> None:
    from ticket_work import attention as at

    details = {
        "restore_failed": {"code": "step_failed"},
        "rule_failed": {"event": "started", "reason": "x"},
        "candidate_link": {"pr_ids": ["p"]},
    }
    for reason in at.REASONS:
        put(item, reason, details.get(reason), T1)
    with item.transaction() as conn:
        gone = ast.clear_on(conn, WID, trigger, now=T2)
        assert ast.clear_on(conn, WID, trigger, now=T3) == ()  # idempotent
    assert gone == at.cleared_by(trigger)
    left = {e[0] for e in entries(item)}
    assert left == set(at.REASONS) - set(gone)


def test_reconcile_sets_clears_and_reports(item: Store) -> None:
    put(item, "pr_idle", None, T1)
    put(item, "agent_failed", {"code": "failed"}, T1)
    put(item, "sync_failed", None, T1)
    with item.transaction() as conn:
        changed = ast.reconcile(
            conn,
            WID,
            {
                "pr_idle": None,
                "agent_failed": Hold({"code": "lost"}),
                "candidate_link": Hold({"pr_ids": ["p"]}),
                "superseded": None,
            },
            actor=ACTOR,
            now=T2,
        )
    assert changed == {"pr_idle": "cleared", "agent_failed": "updated", "candidate_link": "added"}
    assert [e[0] for e in entries(item)] == ["agent_failed", "sync_failed", "candidate_link"]
    with item.transaction() as conn:  # a second run changes nothing
        assert ast.reconcile(conn, WID, {"agent_failed": Hold({"code": "lost"})}, actor=ACTOR) == {}


def test_reconcile_refuses_an_unknown_reason_before_writing(item: Store) -> None:
    with pytest.raises(AttentionError):
        with item.transaction() as conn:
            ast.reconcile(conn, WID, {"pr_idle": Hold(), "bogus": Hold()}, actor=ACTOR)
    assert entries(item) == []
