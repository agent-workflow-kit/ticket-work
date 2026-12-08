"""``prune``: what it deletes, what it must keep, every refusal, dry run, rollback, leases."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from tests.helpers import assert_golden, validate_against
from tests.storefix import (
    OLD,
    RECENT,
    add_event,
    add_finished,
    add_item,
    add_link,
    add_pending,
    count,
    open_store,
    run,
    setup_environment,
    state_path,
)
from ticket_work import prune as prune_module
from ticket_work.audit import append_audit
from ticket_work.leases import Leases
from ticket_work.store import Store

HUMAN = ("--actor", "human:me")


@pytest.fixture(autouse=True)
def environment(monkeypatch: pytest.MonkeyPatch) -> None:
    setup_environment(monkeypatch)


def attention() -> str:
    return json.dumps([{"reason": "restore_failed", "detail": None, "since": OLD}])


def agent(status: str, agent_id: str = "ag-1") -> str:
    return json.dumps({"id": agent_id, "status": status, "needs_attention": None})


def seed() -> None:
    with open_store() as store:
        add_finished(store, "s:P-1", "merged")
        add_link(store, "s:P-1", "p1")
        add_link(store, "s:P-1", "p2")
        add_event(store, "s:P-1", "pr_opened", "k1", OLD)
        add_event(store, "s:P-1", "pr_merged", "k2", OLD)
        add_pending(store, "s:P-1", "pd-aaaaaaaa", status="confirmed", resolved=OLD)
        add_pending(store, "s:P-1", "pd-bbbbbbbb", status="rejected", resolved=OLD)
        add_pending(store, "s:P-1", "pd-cccccccc", status="expired", resolved=OLD)
        add_finished(
            store,
            "s:P-2",
            "stopped",
            cleanup_teardown="not_needed",
            agent=agent("parked", "ag-left"),
        )
        add_finished(store, "s:P-3", "failed", agent=agent("torn_down"))
        add_finished(store, "s:P-4", "merged", cleanup_teardown="refused")
        add_finished(store, "s:P-5", "merged", cleanup_claim="held")
        add_finished(store, "s:P-6", "failed", attention=attention())
        add_finished(store, "s:P-7", "merged")
        add_pending(store, "s:P-7", "pd-dddddddd")  # open
        add_item(store, "s:P-8", phase="working", updated=OLD, cleanup_teardown="not_needed")
        add_pending(store, "s:P-8", "pd-eeeeeeee", status="expired", resolved=OLD)  # stale
        add_pending(
            store, "s:P-8", "pd-ffffffff", status="expired", resolved="2026-12-01T00:00:00Z"
        )
        add_pending(store, "s:P-8", "pd-gggggggg", status="confirmed", resolved=OLD)  # kept
        add_item(
            store,
            "s:P-9",
            phase="merged",
            cleanup_teardown="done",
            cleanup_claim="released",
            updated=RECENT,
        )
        store.conn.execute(
            "INSERT INTO outbox(event_id, hook, payload, created) "
            "VALUES ('ev-1', 'post-link', '{}', ?)",
            (RECENT,),
        )


def ids(store: Store) -> list[str]:
    return [r[0] for r in store.conn.execute("SELECT id FROM work_items ORDER BY id")]


def pending_ids(store: Store) -> list[str]:
    return [r[0] for r in store.conn.execute("SELECT id FROM pending ORDER BY id")]


EXPECTED_REMOVED = {"work_items": 3, "links": 2, "pending_resolved": 2, "pending_expired": 2}
KEPT = ["s:P-4", "s:P-5", "s:P-6", "s:P-7", "s:P-8", "s:P-9"]


def test_prune_without_a_state_directory_is_zero_and_creates_nothing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, out, _ = run(capsys, "prune")
    assert code == 0
    validate_against("cli/prune.json", out)
    assert out == {
        "dry_run": False,
        "removed": {"work_items": 0, "links": 0, "pending_resolved": 0, "pending_expired": 0},
        "skipped": 0,
        "warnings": [],
    }
    assert not state_path().exists()


def test_prune_deletes_finished_items_with_their_children_and_keeps_the_rest(
    capsys: pytest.CaptureFixture[str],
) -> None:
    seed()
    code, out, _ = run(capsys, "prune")
    assert code == 0
    validate_against("cli/prune.json", out)
    assert out["removed"] == EXPECTED_REMOVED
    assert out["skipped"] == 4  # P-4 teardown refused, P-5 claim held, P-6 attention, P-7 pending
    assert out["dry_run"] is False
    assert [w["code"] for w in out["warnings"]] == ["agent_left"]
    with open_store() as store:
        assert ids(store) == KEPT
        assert pending_ids(store) == ["pd-dddddddd", "pd-ffffffff", "pd-gggggggg"]
        assert count(store, "links") == 0 and count(store, "events") == 0
        assert store.conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert count(store, "outbox") == 1  # undelivered hook events are never pruned
        assert count(store, "leases") == 0  # every lease taken was released
    assert_golden("readside/prune.json", json.dumps(out, indent=1) + "\n")


def test_prune_is_idempotent(capsys: pytest.CaptureFixture[str]) -> None:
    seed()
    run(capsys, "prune")
    code, out, _ = run(capsys, "prune")
    assert code == 0
    assert out["removed"] == {
        "work_items": 0,
        "links": 0,
        "pending_resolved": 0,
        "pending_expired": 0,
    }
    assert out["skipped"] == 4


def test_dry_run_reports_the_same_counts_and_changes_nothing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    seed()
    with open_store() as store:
        before = (ids(store), pending_ids(store), count(store, "links"), count(store, "events"))
    log = state_path() / "log.jsonl"
    code, dry, _ = run(capsys, "prune", "--dry-run")
    assert code == 0 and dry["dry_run"] is True
    validate_against("cli/prune.json", dry)
    with open_store() as store:
        assert (
            ids(store),
            pending_ids(store),
            count(store, "links"),
            count(store, "events"),
        ) == before
        assert count(store, "leases") == 0  # a dry run takes no lease
    assert not log.exists()
    code, real, _ = run(capsys, "prune")
    assert dry["removed"] == real["removed"] == EXPECTED_REMOVED
    assert dry["skipped"] == real["skipped"] and dry["warnings"] == real["warnings"]


def test_agent_left_warning_names_the_agent_and_skips_torn_down_ones(
    capsys: pytest.CaptureFixture[str],
) -> None:
    seed()
    with open_store() as store:
        add_finished(
            store, "s:P-10", "merged", cleanup_teardown="done", agent=agent("live", "ag-x")
        )
        add_finished(
            store, "s:P-11", "merged", cleanup_teardown="not_needed", agent=agent("live", "ag-y")
        )
    out = run(capsys, "prune")[1]
    messages = [w["message"] for w in out["warnings"]]
    assert messages == [
        "agent ag-y of s:P-11 was not torn down",
        "agent ag-left of s:P-2 was not torn down",
    ]
    assert {w["tool"] for w in out["warnings"]} == {"agent-spawn"}


def test_older_than_overrides_retention_and_validates(capsys: pytest.CaptureFixture[str]) -> None:
    seed()
    out = run(capsys, "prune", "--older-than", "400d")[1]
    assert out["removed"]["work_items"] == 0
    for bad in ("30", "d", "1y", "-1d", "1.5d", "99999999d", "30D", ""):
        code, out, _ = run(capsys, "prune", "--older-than", bad)
        assert code == 2 and out["error"]["code"] == "invalid_argument", bad
    out = run(capsys, "prune", "--older-than", "0s")[1]
    assert out["removed"]["work_items"] == 3 + 1  # P-9 is now older than the cutoff too


def test_pending_retention_comes_from_the_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed()
    config = tmp_path / "c.yaml"
    config.write_text("retention: {pending: 1d}\n", encoding="utf-8")
    out = run(capsys, "--config", str(config), "prune")[1]
    # pd-ffffffff (resolved 6 days before the clock) now counts as old as well
    assert out["removed"]["pending_expired"] == 3


def test_prune_writes_one_log_record_per_deleted_item_and_leaves_audit_alone(
    capsys: pytest.CaptureFixture[str],
) -> None:
    seed()
    append_audit(
        state_path(),
        {
            "actor": "human:me",
            "decision_id": [],
            "attempt_id": "at-aaaaaaaaaaaaaaaa",
            "target": "s:P-1",
            "action": "link",
            "inputs": {},
            "result": "ok",
            "changed": True,
            "reason": None,
        },
    )
    audit = state_path() / "audit.jsonl"
    before = audit.read_bytes()
    run(capsys, "--decision-id", "d1", *HUMAN, "prune")
    assert audit.read_bytes() == before
    records = [json.loads(x) for x in (state_path() / "log.jsonl").read_text().splitlines()]
    assert [r["work_id"] for r in records] == ["s:P-1", "s:P-2", "s:P-3"]
    for record in records:
        validate_against("log.json", record)
        assert record["event"] == "prune" and record["outcome"] == "deleted"
        assert record["actor"] == "human:me" and record["decision_ids"] == ["d1"]


def test_a_failure_in_the_transaction_rolls_everything_back(
    capsys: pytest.CaptureFixture[str],
) -> None:
    seed()
    with open_store() as store:
        store.conn.execute(
            "CREATE TRIGGER no_delete BEFORE DELETE ON work_items WHEN old.id = 's:P-3' "
            "BEGIN SELECT RAISE(ABORT, 'boom'); END"
        )
        before = (ids(store), pending_ids(store), count(store, "links"), count(store, "events"))
    code, out, _ = run(capsys, "prune")
    assert code == 1 and out["error"]["reason"] == "state_io"
    assert "boom" not in json.dumps(out)
    with open_store() as store:
        assert (
            ids(store),
            pending_ids(store),
            count(store, "links"),
            count(store, "events"),
        ) == before
        assert count(store, "leases") == 0
    assert not (state_path() / "log.jsonl").exists()  # nothing was deleted, nothing is logged


def test_a_crash_after_the_children_leaves_the_item_whole(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seed()

    def crash(conn: Any, work_id: str) -> None:
        conn.execute("DELETE FROM links WHERE work_id = ?", (work_id,))
        conn.execute("DELETE FROM events WHERE work_id = ?", (work_id,))
        raise KeyboardInterrupt

    monkeypatch.setattr(prune_module, "_delete_item", crash)
    with pytest.raises(KeyboardInterrupt):
        run(capsys, "prune")
    with open_store() as store:
        assert count(store, "links") == 2 and count(store, "events") == 2
        assert "s:P-1" in ids(store)
        assert count(store, "leases") == 0


def test_a_live_ticket_lease_keeps_the_item(capsys: pytest.CaptureFixture[str]) -> None:
    seed()
    with open_store() as store:
        lease = Leases(store).acquire("ticket", "s:P-2", timeout=0)
        out = run(capsys, "prune")[1]
        assert "s:P-2" in ids(store)
        lease.release()
    assert out["removed"]["work_items"] == 2 and out["skipped"] == 5


def test_the_lease_of_a_dead_holder_is_taken_over(capsys: pytest.CaptureFixture[str]) -> None:
    seed()
    with open_store() as store:
        store.conn.execute(
            "INSERT INTO leases(kind, key, pid, pid_start, boot_id, taken_at, generation) "
            "VALUES ('ticket', 's:P-2', 4194999, 'x', 'no-such-boot', 1.0, 1)"
        )
    assert run(capsys, "prune")[1]["removed"]["work_items"] == 3


def test_an_item_that_changed_after_the_selection_is_kept(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The transaction reads every selected item again: a restart between the two keeps it."""
    seed()
    original = Leases.acquire

    def acquire(self: Leases, kind: str, key: str, **kwargs: Any) -> Any:
        lease = original(self, kind, key, **kwargs)
        if key == "s:P-1":
            self.store.conn.execute("UPDATE work_items SET phase = 'working' WHERE id = 's:P-1'")
        return lease

    monkeypatch.setattr(Leases, "acquire", acquire)
    out = run(capsys, "prune")[1]
    assert out["removed"]["work_items"] == 2
    with open_store() as store:
        assert "s:P-1" in ids(store) and count(store, "links") == 2


# --- prompt files ---------------------------------------------------------------------------------


def make_prompts() -> Path:
    with open_store():
        pass
    directory = state_path() / "prompts"
    directory.mkdir(mode=0o700)
    old = directory / ("a" * 32 + ".md")
    young = directory / ("b" * 32 + ".md")
    odd = directory / "notes.txt"
    for path in (old, young, odd):
        path.write_text("x")
    from tests.storefix import NOW

    stamp = NOW.timestamp()
    os.utime(old, (stamp - 2 * 86400, stamp - 2 * 86400))
    os.utime(odd, (stamp - 2 * 86400, stamp - 2 * 86400))
    os.utime(young, (stamp - 3600, stamp - 3600))
    return directory


def test_prune_deletes_prompt_files_older_than_a_day(capsys: pytest.CaptureFixture[str]) -> None:
    directory = make_prompts()
    assert run(capsys, "prune", "--dry-run")[0] == 0
    assert sorted(p.name for p in directory.iterdir()) == [
        "a" * 32 + ".md",
        "b" * 32 + ".md",
        "notes.txt",
    ]
    assert run(capsys, "prune")[0] == 0
    assert sorted(p.name for p in directory.iterdir()) == ["b" * 32 + ".md", "notes.txt"]


def test_prompt_sweep_never_follows_a_symbolic_link(capsys: pytest.CaptureFixture[str]) -> None:
    from tests.storefix import NOW

    directory = make_prompts()
    victim = state_path() / "victim"
    victim.write_text("keep")
    stamp = NOW.timestamp() - 9 * 86400
    os.utime(victim, (stamp, stamp))
    link = directory / ("c" * 32 + ".md")
    link.symlink_to(victim)
    run(capsys, "prune")
    assert victim.read_text() == "keep" and link.is_symlink()


def test_prune_creates_no_prompts_directory(capsys: pytest.CaptureFixture[str]) -> None:
    with open_store():
        pass
    run(capsys, "prune")
    assert not (state_path() / "prompts").exists()


def test_an_unsafe_prompts_directory_is_a_warning_not_a_failure(
    capsys: pytest.CaptureFixture[str],
) -> None:
    seed()
    directory = make_prompts()
    os.chmod(directory, 0o777)
    code, out, _ = run(capsys, "prune")
    assert code == 0 and out["removed"]["work_items"] == 3
    assert [w["code"] for w in out["warnings"]][-1] == "prompt_sweep_failed"
    validate_against("cli/prune.json", out)


# --- prune --item ---------------------------------------------------------------------------------


def test_item_deletes_one_finished_item_of_any_age(capsys: pytest.CaptureFixture[str]) -> None:
    seed()
    code, out, _ = run(capsys, *HUMAN, "prune", "--item", "p-9")  # recent, lower case key
    assert code == 0
    validate_against("cli/prune.json", out)
    assert out["removed"] == {
        "work_items": 1,
        "links": 0,
        "pending_resolved": 0,
        "pending_expired": 0,
    }
    with open_store() as store:
        assert "s:P-9" not in ids(store) and len(ids(store)) == 8
        assert pending_ids(store).count("pd-eeeeeeee") == 1  # no pending sweep with --item


def test_item_deletes_the_children_too(capsys: pytest.CaptureFixture[str]) -> None:
    seed()
    out = run(capsys, *HUMAN, "prune", "--item", "s:P-1")[1]
    assert out["removed"] == {
        "work_items": 1,
        "links": 2,
        "pending_resolved": 2,
        "pending_expired": 1,
    }
    with open_store() as store:
        assert count(store, "links") == 0 and count(store, "events") == 0
        assert store.conn.execute("PRAGMA foreign_key_check").fetchall() == []
    records = (state_path() / "log.jsonl").read_text().splitlines()
    assert [json.loads(r)["work_id"] for r in records] == ["s:P-1"]


def test_item_ignores_attention_but_not_cleanup(capsys: pytest.CaptureFixture[str]) -> None:
    seed()
    assert run(capsys, *HUMAN, "prune", "--item", "P-6")[0] == 0  # attention only


@pytest.mark.parametrize(
    ("key", "phase", "teardown", "claim"),
    [
        ("P-8", "working", "not_needed", "held"),
        ("P-4", "merged", "refused", "released"),
        ("P-5", "merged", "done", "held"),
    ],
)
def test_item_refusals_are_exit_20_not_active_with_details(
    key: str, phase: str, teardown: str, claim: str, capsys: pytest.CaptureFixture[str]
) -> None:
    seed()
    with open_store() as store:
        store.conn.execute(
            "UPDATE work_items SET phase = ?, cleanup_teardown = ?, cleanup_claim = ? "
            "WHERE key = ?",
            (phase, teardown, claim, key),
        )
        before = ids(store)
    code, out, _ = run(capsys, *HUMAN, "prune", "--item", key)
    assert code == 20
    validate_against("cli/error.json", out)
    error = out["error"]
    assert (error["code"], error["reason"]) == ("refused", "not_active")
    assert error["details"] == {"phase": phase, "cleanup": {"teardown": teardown, "claim": claim}}
    with open_store() as store:
        assert ids(store) == before and count(store, "leases") == 0


@pytest.mark.parametrize("phase", ["pending", "applying", "starting", "working", "in_review"])
def test_item_refuses_every_unfinished_phase(
    phase: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with open_store() as store:
        add_item(store, "s:P-1", phase=phase, cleanup_teardown="done", cleanup_claim="released")
    code, out, _ = run(capsys, *HUMAN, "prune", "--item", "P-1")
    assert code == 20 and out["error"]["details"]["phase"] == phase


def test_item_refuses_an_unknown_cleanup_value(capsys: pytest.CaptureFixture[str]) -> None:
    with open_store() as store:
        add_finished(store, "s:P-1", "merged", cleanup_teardown="from_the_future")
    assert run(capsys, *HUMAN, "prune", "--item", "P-1")[0] == 20


def test_item_refuses_an_open_pending_record(capsys: pytest.CaptureFixture[str]) -> None:
    seed()
    code, out, _ = run(capsys, *HUMAN, "prune", "--item", "P-7")
    assert code == 20 and out["error"]["reason"] == "not_active"
    assert "pending" in out["error"]["message"]
    with open_store() as store:
        assert "s:P-7" in ids(store)


def test_item_refusals_apply_to_a_dry_run_too(capsys: pytest.CaptureFixture[str]) -> None:
    seed()
    assert run(capsys, *HUMAN, "prune", "--item", "P-8", "--dry-run")[0] == 20
    code, out, _ = run(capsys, *HUMAN, "prune", "--item", "P-1", "--dry-run")
    assert code == 0 and out["dry_run"] is True and out["removed"]["work_items"] == 1
    with open_store() as store:
        assert "s:P-1" in ids(store)


def test_item_not_found_ambiguous_and_malformed(capsys: pytest.CaptureFixture[str]) -> None:
    seed()
    assert run(capsys, *HUMAN, "prune", "--item", "NOPE-1")[0] == 10
    with open_store() as store:
        add_finished(store, "t:P-1", "merged")
    code, out, _ = run(capsys, *HUMAN, "prune", "--item", "P-1")
    assert code == 21 and out["error"]["details"]["candidates"] == ["s:P-1", "t:P-1"]
    assert run(capsys, *HUMAN, "prune", "--item", "t:P-1")[0] == 0
    assert run(capsys, *HUMAN, "prune", "--item", "not a key")[0] == 2


def test_item_needs_a_human_and_excludes_older_than(capsys: pytest.CaptureFixture[str]) -> None:
    seed()
    code, out, _ = run(capsys, "--actor", "auto:cron", "prune", "--item", "P-1")
    assert code == 2 and out["error"]["reason"] == "human_only"
    code, out, _ = run(capsys, *HUMAN, "prune", "--item", "P-1", "--older-than", "1d")
    assert code == 2 and out["error"]["reason"] == "invalid_combination"
    with open_store() as store:
        assert "s:P-1" in ids(store)


def test_item_with_a_live_lease_is_busy(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seed()
    monkeypatch.setattr(prune_module, "ITEM_LEASE_WAIT", 0.0)
    with open_store() as store:
        lease = Leases(store).acquire("ticket", "s:P-1", timeout=0)
        code, out, _ = run(capsys, *HUMAN, "prune", "--item", "P-1")
        assert "s:P-1" in ids(store)
        lease.release()
    assert code == 20 and out["error"]["reason"] == "busy"


def test_item_without_a_state_directory_is_exit_10(capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, *HUMAN, "prune", "--item", "P-1")
    assert code == 10 and out["error"]["code"] == "not_found"
    assert not state_path().exists()


# --- text output ----------------------------------------------------------------------------------


def test_text_output_and_quiet(capsys: pytest.CaptureFixture[str]) -> None:
    seed()
    code, text, err = run(capsys, "prune", "--dry-run", json_mode=False)
    assert code == 0
    assert text == (
        "would remove 3 work items, 2 links, 2 resolved and 2 expired pending records; skipped 4\n"
    )
    assert err == "warning: agent_left: agent ag-left of s:P-2 was not torn down\n"
    code, text, err = run(capsys, "--quiet", "prune", json_mode=False)
    assert (code, text) == (0, "")
    assert err == "warning: agent_left: agent ag-left of s:P-2 was not torn down\n"


def test_warning_text_is_sanitized(capsys: pytest.CaptureFixture[str]) -> None:
    with open_store() as store:
        hostile = "ag" + chr(0x1B) + "[31m" + chr(0x202E)
        add_finished(
            store, "s:P-1", "merged", cleanup_teardown="not_needed", agent=agent("live", hostile)
        )
    _, _, err = run(capsys, "prune", json_mode=False)
    assert chr(0x1B) not in err and chr(0x202E) not in err and "<U+001B>" in err


# --- review fixes ---------------------------------------------------------------------------------


def test_item_with_an_invalid_key_and_no_store_is_a_usage_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, out, _ = run(capsys, *HUMAN, "prune", "--item", "not a key")
    assert code == 2 and out["error"]["code"] == "invalid_argument"
    assert not state_path().exists()


def test_dry_run_counts_a_live_lease_like_a_real_run(capsys: pytest.CaptureFixture[str]) -> None:
    seed()
    with open_store() as store:
        lease = Leases(store).acquire("ticket", "s:P-2", timeout=0)
        dry = run(capsys, "prune", "--dry-run")[1]
        real = run(capsys, "prune")[1]
        lease.release()
    assert dry["dry_run"] is True and real["dry_run"] is False
    assert dry["removed"] == real["removed"] and dry["skipped"] == real["skipped"]
    assert real["removed"]["work_items"] == 2 and real["skipped"] == 5


def test_item_dry_run_reports_a_live_lease_as_busy_like_a_real_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seed()
    monkeypatch.setattr(prune_module, "ITEM_LEASE_WAIT", 0.0)
    with open_store() as store:
        lease = Leases(store).acquire("ticket", "s:P-1", timeout=0)
        dry = run(capsys, *HUMAN, "prune", "--item", "P-1", "--dry-run")
        real = run(capsys, *HUMAN, "prune", "--item", "P-1")
        lease.release()
    assert dry[0] == real[0] == 20
    assert dry[1]["error"]["reason"] == real[1]["error"]["reason"] == "busy"


def test_an_item_updated_after_the_selection_is_kept(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The transaction checks the age again: a row bumped after the selection is not deleted."""
    seed()
    original = Leases.acquire

    def acquire(self: Leases, kind: str, key: str, **kwargs: Any) -> Any:
        lease = original(self, kind, key, **kwargs)
        if key == "s:P-1":
            self.store.conn.execute(
                "UPDATE work_items SET updated = ? WHERE id = 's:P-1'", (RECENT,)
            )
        return lease

    monkeypatch.setattr(Leases, "acquire", acquire)
    out = run(capsys, "prune")[1]
    assert out["removed"]["work_items"] == 2
    with open_store() as store:
        assert "s:P-1" in ids(store)


def test_quiet_suppresses_only_the_summary_line(capsys: pytest.CaptureFixture[str]) -> None:
    seed()
    code, text, err = run(capsys, "--quiet", "prune", "--dry-run", json_mode=False)
    assert (code, text) == (0, "")
    assert err == "warning: agent_left: agent ag-left of s:P-2 was not torn down\n"


def test_quiet_with_json_prints_the_warnings_in_the_document_only(
    capsys: pytest.CaptureFixture[str],
) -> None:
    seed()
    code, out, err = run(capsys, "--quiet", "prune", "--dry-run")
    assert code == 0 and err == "" and out["warnings"][0]["code"] == "agent_left"


@pytest.mark.parametrize("bad", ["999999w", "999999d"])
def test_older_than_overflow_is_a_usage_error(bad: str, capsys: pytest.CaptureFixture[str]) -> None:
    seed()
    code, out, _ = run(capsys, "prune", "--older-than", bad)
    assert code == 2 and out["error"]["code"] == "invalid_argument"


@pytest.mark.parametrize("key", ["work", "pending"])
def test_a_retention_that_overflows_keeps_everything(
    key: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seed()
    config = tmp_path / "c.yaml"
    config.write_text(f"retention: {{{key}: 999999w}}\n", encoding="utf-8")
    code, out, _ = run(capsys, "--config", str(config), "prune", "--dry-run")
    assert code == 0
    validate_against("cli/prune.json", out)
    if key == "work":
        assert out["removed"]["work_items"] == 0
    else:
        assert out["removed"]["pending_expired"] == 1  # only the child of a deleted item


def test_more_than_the_cap_of_warnings_are_truncated(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with open_store() as store:
        for n in range(prune_module.MAX_WARNINGS + 10):
            add_finished(
                store, f"s:W-{n}", "merged", cleanup_teardown="not_needed", agent=agent("live")
            )
    code, out, _ = run(capsys, "prune", "--dry-run")
    assert code == 0
    validate_against("cli/prune.json", out)
    assert len(out["warnings"]) == 256
    assert out["warnings"][-1]["code"] == "warnings_truncated"
    assert out["warnings"][-1]["message"] == "11 more warnings not shown"


def test_a_hostile_board_is_not_copied_into_a_warning(capsys: pytest.CaptureFixture[str]) -> None:
    with open_store() as store:
        add_finished(
            store,
            "s:P-1",
            "merged",
            cleanup_teardown="not_needed",
            board="Bad\nboard" + chr(0x1B),
            agent=agent("live"),
        )
    code, out, _ = run(capsys, "prune", "--dry-run")
    assert code == 0
    validate_against("cli/prune.json", out)
    assert out["warnings"][0]["board"] is None


def test_item_refusal_names_the_open_pending_record(capsys: pytest.CaptureFixture[str]) -> None:
    seed()
    out = run(capsys, *HUMAN, "prune", "--item", "P-7")[1]
    assert "pd-dddddddd" in out["error"]["message"]
