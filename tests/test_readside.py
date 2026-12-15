"""``list``, ``show`` and ``export``: filters, retention, lookup, sanitizing, schemas, goldens."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from tests.helpers import assert_golden, validate_against
from tests.storefix import (
    NOW,
    OLD,
    RECENT,
    add_event,
    add_finished,
    add_item,
    add_link,
    add_pending,
    open_store,
    run,
    setup_environment,
    state_path,
)
from ticket_work import durations
from ticket_work.audit import append_audit
from ticket_work.leases import Leases


@pytest.fixture(autouse=True)
def environment(monkeypatch: pytest.MonkeyPatch) -> None:
    setup_environment(monkeypatch)


def attention(*reasons: tuple[str, str]) -> str:
    return json.dumps([{"reason": r, "detail": None, "since": s} for r, s in reasons])


def seed_mixed() -> None:
    with open_store() as store:
        add_item(store, "s:K-1", title="working one", updated="2026-12-07T11:00:00Z")
        add_item(
            store,
            "s:K-2",
            phase="in_review",
            board="other",
            title="in review",
            updated="2026-12-07T11:30:00Z",
            attention=attention(("pr_idle", "2026-12-07T09:00:00Z")),
            job=json.dumps({"id": "job-1", "status": "running", "foreground": False}),
            agent=json.dumps({"id": "ag-1", "status": "live", "needs_attention": None}),
        )
        add_finished(store, "s:K-3", "merged")
        add_finished(store, "s:K-4", "stopped", attention=attention(("restore_failed", OLD)))
        add_finished(store, "s:K-5", "failed", cleanup_teardown="pending")
        add_item(
            store,
            "s:K-6",
            phase="merged",
            cleanup_teardown="done",
            cleanup_claim="released",
            updated="2026-12-07T09:00:00Z",
            title="merged today",
        )
        add_link(store, "s:K-1", "p1", state="linked")
        add_link(store, "s:K-2", "p2", url="https://host/o/r/pull/2", counts=1)
        store.conn.execute("UPDATE links SET facts = ? WHERE pr_id = 'p2'", (json.dumps(FACTS),))
        add_pending(store, "s:K-2")


FACTS = {
    "state": "open",
    "draft": True,
    "head_sha": "abcdef1",
    "head_ref": "feat/k-2",
    "base_ref": "main",
    "is_fork": False,
    "merged_head_sha": None,
    "updated_at": RECENT,
    "activity_at": RECENT,
}


def ids(out: dict[str, Any]) -> list[str]:
    return [i["id"] for i in out["items"]]


# --- list -----------------------------------------------------------------------------------------


def test_list_without_a_state_directory_is_empty_and_creates_nothing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, out, _ = run(capsys, "list")
    assert code == 0 and out == {"items": [], "count": 0}
    validate_against("cli/list.json", out)
    assert not state_path().exists()


def test_list_with_a_state_directory_but_no_database_creates_no_database(
    capsys: pytest.CaptureFixture[str],
) -> None:
    state_path().mkdir(parents=True, mode=0o700)
    assert run(capsys, "list")[1] == {"items": [], "count": 0}
    assert not (state_path() / "state.db").exists()


def test_list_orders_by_updated_descending_and_matches_the_schema(
    capsys: pytest.CaptureFixture[str],
) -> None:
    seed_mixed()
    code, out, _ = run(capsys, "list")
    assert code == 0
    validate_against("cli/list.json", out)
    # Old finished items without attention or open cleanup are hidden (K-3).
    assert ids(out) == ["s:K-2", "s:K-1", "s:K-6", "s:K-4", "s:K-5"]
    assert out["count"] == 5
    assert_golden("readside/list.json", json.dumps(out, indent=1) + "\n")


def test_list_all_shows_every_item(capsys: pytest.CaptureFixture[str]) -> None:
    seed_mixed()
    out = run(capsys, "list", "--all")[1]
    assert ids(out)[:3] == ["s:K-2", "s:K-1", "s:K-6"] and len(ids(out)) == 6


def test_list_keeps_old_finished_items_with_attention_or_outstanding_cleanup(
    capsys: pytest.CaptureFixture[str],
) -> None:
    seed_mixed()
    shown = ids(run(capsys, "list")[1])
    assert "s:K-4" in shown  # attention
    assert "s:K-5" in shown  # cleanup.teardown pending
    assert "s:K-3" not in shown
    with open_store() as store:
        add_finished(store, "s:K-7", "stopped", cleanup_teardown="refused")
        add_finished(store, "s:K-8", "merged", cleanup_claim="held")
    shown = ids(run(capsys, "list")[1])
    assert "s:K-7" in shown  # refused teardown
    assert "s:K-8" not in shown  # a held claim alone does not keep it in the default view


def test_list_needs_attention_ignores_the_age_rule(capsys: pytest.CaptureFixture[str]) -> None:
    seed_mixed()
    out = run(capsys, "list", "--needs-attention")[1]
    assert ids(out) == ["s:K-2", "s:K-4"]
    assert all(item["needs_attention"] for item in out["items"])


def test_list_shows_reason_names_only_in_attention(capsys: pytest.CaptureFixture[str]) -> None:
    seed_mixed()
    out = run(capsys, "list", "--all")[1]
    row = next(i for i in out["items"] if i["id"] == "s:K-2")
    assert row["attention"] == ["pr_idle"]
    assert "detail" not in json.dumps(row)


BOARDS = """\
boards:
  main:
    site: s1
    repos:
      - {match: {}, repo: host/o/r, base: main}
    status_map:
      started: {to: Doing, from: [Todo]}
  other:
    site: s2
    repos:
      - {match: {}, repo: host/o/r, base: main}
    status_map:
      started: {to: Doing, from: [Todo]}
"""


def test_list_filters(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    seed_mixed()
    config = tmp_path / "boards.yaml"
    config.write_text(BOARDS, encoding="utf-8")
    assert ids(run(capsys, "--config", str(config), "list", "--board", "other")[1]) == ["s:K-2"]
    assert ids(run(capsys, "--config", str(config), "list", "--board", "main")[1]) == [
        "s:K-1",
        "s:K-6",
        "s:K-4",
        "s:K-5",
    ]
    assert ids(run(capsys, "list", "--phase", "working")[1]) == ["s:K-1"]
    assert ids(run(capsys, "list", "--phase", "working", "--phase", "in_review")[1]) == [
        "s:K-2",
        "s:K-1",
    ]
    labels = ("--label", "repo=host/o/r", "--label", "board=other")
    assert ids(run(capsys, "list", *labels)[1]) == ["s:K-2"]
    assert ids(run(capsys, "list", "--label", "ticket=K-1")[1]) == ["s:K-1"]
    assert run(capsys, "list", "--label", "ticket=NOPE-1")[1]["items"] == []


def test_list_pr_filter_matches_url_and_display_form_and_ands_with_labels(
    capsys: pytest.CaptureFixture[str],
) -> None:
    seed_mixed()
    assert ids(run(capsys, "list", "--pr", "https://host/o/r/pull/2")[1]) == ["s:K-2"]
    assert ids(run(capsys, "list", "--pr", "host/o/r#2")[1]) == ["s:K-2"]
    assert ids(run(capsys, "list", "--pr", "p2")[1]) == ["s:K-2"]
    assert run(capsys, "list", "--pr", "host/o/r#9")[1]["items"] == []
    assert ids(run(capsys, "list", "--pr", "host/o/r#2", "--label", "board=other")[1]) == ["s:K-2"]
    assert run(capsys, "list", "--pr", "host/o/r#2", "--label", "board=main")[1]["items"] == []


def test_list_pr_filter_skips_an_ignored_link(capsys: pytest.CaptureFixture[str]) -> None:
    seed_mixed()
    with open_store() as store:
        store.conn.execute("UPDATE links SET state = 'ignored' WHERE pr_id = 'p2'")
    assert run(capsys, "list", "--pr", "host/o/r#2")[1]["items"] == []


@pytest.mark.parametrize("label", ["nokv", "=v", "k="])
def test_list_malformed_label_is_a_usage_error(
    label: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = run(capsys, "list", "--label", label)
    assert code == 2 and out["error"]["code"] == "invalid_argument"


def test_list_prs_carry_the_facts_of_the_link(capsys: pytest.CaptureFixture[str]) -> None:
    seed_mixed()
    out = run(capsys, "list")[1]
    k2 = next(i for i in out["items"] if i["id"] == "s:K-2")
    assert k2["prs"] == [
        {
            "pr": "https://host/o/r/pull/2",
            "pr_state": "open",
            "draft": True,
            "link_state": "linked",
            "counts": True,
        }
    ]
    k1 = next(i for i in out["items"] if i["id"] == "s:K-1")
    assert k1["prs"][0]["pr_state"] is None and k1["prs"][0]["draft"] is None


def test_list_is_deterministic_with_equal_timestamps(capsys: pytest.CaptureFixture[str]) -> None:
    with open_store() as store:
        for key in ("K-3", "K-1", "K-2"):
            add_item(store, f"s:{key}")
    assert ids(run(capsys, "list")[1]) == ["s:K-1", "s:K-2", "s:K-3"]


def test_list_text_output_is_golden_and_sanitized(capsys: pytest.CaptureFixture[str]) -> None:
    seed_mixed()
    with open_store() as store:
        add_item(store, "s:K-9", title="evil \x1b[2J\u202etitle\nforged: line", updated=RECENT)
    code, text, err = run(capsys, "list", json_mode=False)
    assert code == 0 and err == ""
    assert "\x1b" not in text and "\u202e" not in text and "forged" in text
    assert text.count("\n") == len(text.splitlines())
    assert_golden("readside/list.txt", text)


def test_list_text_without_items(capsys: pytest.CaptureFixture[str]) -> None:
    assert run(capsys, "list", json_mode=False)[1] == "no work items\n"


def test_list_does_not_write_the_store(capsys: pytest.CaptureFixture[str]) -> None:
    seed_mixed()
    db = state_path() / "state.db"
    before = (db.stat().st_mtime_ns, db.stat().st_size)
    run(capsys, "list", "--all")
    with open_store() as store:
        assert store.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0
    assert (db.stat().st_size,) == (before[1],)


# --- show -----------------------------------------------------------------------------------------


def seed_show() -> None:
    with open_store() as store:
        add_item(
            store,
            "s:K-1",
            requested_keys=json.dumps(["OLD-9"]),
            title="the title",
            claim=json.dumps(
                {"expires_at": "2026-12-07T13:00:00Z", "renewed_at": RECENT, "state": "ok"}
            ),
            previous=json.dumps({"status": "To Do", "sprint_ids": [4]}),
            started_status="In Progress",
            steps=json.dumps([{"step": "transition", "status": "applied"}]),
            job=json.dumps({"id": None, "status": "running", "foreground": True, "pid": 7}),
            agent=json.dumps({"id": "ag-1", "status": "live", "needs_attention": "blocked"}),
            last_report=json.dumps({"status": "blocked", "summary": "need input\nline two"}),
            last_artifact=json.dumps(
                {
                    "prs": [{"url": "https://host/o/r/pull/1", "pr_id": "p1", "verdict": "linked"}],
                    "branch": "feat/k-1",
                    "summary_sha256": "a" * 64,
                    "secret": "dropped",
                }
            ),
            rejected_claims=json.dumps([{"url": "https://host/o/r/pull/9", "why": "fork"}]),
            merge_wait="others_open",
            attention=attention(
                ("pr_idle", "2026-12-07T08:00:00Z"), ("agent_blocked", "2026-12-07T09:00:00Z")
            ),
            settings=json.dumps({"secret": "x"}),
            run_token="tok",
            pending_answer="private",
        )
        add_link(store, "s:K-1", "p1", state="linked", repo_display="host/o/r")
        store.conn.execute("UPDATE links SET facts = ? WHERE pr_id = 'p1'", (json.dumps(FACTS),))
        add_pending(store, "s:K-1", "pd-aaaaaaaa", expires="2026-12-14T10:00:00Z")  # fixed: golden
        add_pending(store, "s:K-1", "pd-bbbbbbbb", expires="2026-12-01T00:00:00Z")
        add_pending(store, "s:K-1", "pd-cccccccc", status="confirmed")
        for n in range(25):
            add_event(store, "s:K-1", "pr_opened", f"k{n:02d}", f"2026-12-07T10:{n:02d}:00Z")


def test_show_prints_the_work_item_and_matches_golden_and_schema(
    capsys: pytest.CaptureFixture[str],
) -> None:
    seed_show()
    code, out, _ = run(capsys, "show", "K-1")
    assert code == 0
    validate_against("cli/show.json", out)
    assert out["lease_age_s"] is None
    assert [e["event_key"] for e in out["events"]][:2] == ["k24", "k23"] and len(
        out["events"]
    ) == 20
    assert out["pending"] == ["pd-aaaaaaaa", "pd-bbbbbbbb"]  # resolved records are not listed
    assert [p["status"] for p in out["pending_records"]] == ["open", "expired"]
    assert [a["reason"] for a in out["attention"]] == ["pr_idle", "agent_blocked"]
    assert out["job"] == {"id": None, "status": "running", "foreground": True}
    assert out["labels"] == ["ticket=K-1", "owner=ticket-work", "repo=host/o/r", "board=main"]
    text = json.dumps(out)
    for private in ("secret", "tok", "private", "pid"):
        assert f'"{private}"' not in text and f': "{private}"' not in text
    assert_golden("readside/show.json", json.dumps(out, indent=1) + "\n")


def test_show_lookup_forms(capsys: pytest.CaptureFixture[str]) -> None:
    seed_show()
    for typed in ("K-1", "k-1", "s:K-1", "s:k-1", "OLD-9", "old-9", "s:OLD-9"):
        code, out, _ = run(capsys, "show", typed)
        assert code == 0 and out["id"] == "s:K-1", typed


def test_show_no_match_is_exit_10(capsys: pytest.CaptureFixture[str]) -> None:
    seed_show()
    for typed in ("K-2", "other:K-1"):
        code, out, _ = run(capsys, "show", typed)
        assert code == 10 and out["error"]["code"] == "not_found"
        validate_against("cli/error.json", out)


def test_show_ambiguous_key_is_exit_21(capsys: pytest.CaptureFixture[str]) -> None:
    with open_store() as store:
        add_item(store, "a:K-1")
        add_item(store, "b:K-1")
    code, out, _ = run(capsys, "show", "K-1")
    assert code == 21 and out["error"]["code"] == "ambiguous_key"
    assert out["error"]["details"]["candidates"] == ["a:K-1", "b:K-1"]
    assert run(capsys, "show", "b:k-1")[0] == 0


@pytest.mark.parametrize("typed", ["", "nokey", "K-", "-1", "s:", ":K-1", "bad site:K-1", "K-1\n"])
def test_show_malformed_key_is_a_usage_error(
    typed: str, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = run(capsys, "show", typed)
    assert code == 2 and out["error"]["code"] == "invalid_argument"
    seed_show()
    assert run(capsys, "show", typed)[0] == 2


def test_show_without_a_state_directory_is_exit_10_and_creates_nothing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, out, _ = run(capsys, "show", "K-1")
    assert code == 10 and out["error"]["code"] == "not_found"
    assert not state_path().exists()


def test_show_reports_the_age_of_a_live_ticket_lease(capsys: pytest.CaptureFixture[str]) -> None:
    seed_show()
    with open_store() as store:
        lease = Leases(store).acquire("ticket", "s:K-1", timeout=0)
        out = run(capsys, "show", "K-1")[1]
        lease.release()
    assert isinstance(out["lease_age_s"], int) and out["lease_age_s"] >= 0
    validate_against("cli/show.json", out)


def test_show_ignores_the_lease_row_of_a_dead_holder(capsys: pytest.CaptureFixture[str]) -> None:
    seed_show()
    with open_store() as store:
        store.conn.execute(
            "INSERT INTO leases(kind, key, pid, pid_start, boot_id, taken_at, generation) "
            "VALUES ('ticket', 's:K-1', 4194999, 'x', 'no-such-boot', 1.0, 1)"
        )
    assert run(capsys, "show", "K-1")[1]["lease_age_s"] is None


def test_show_text_sanitizes_every_untrusted_field(capsys: pytest.CaptureFixture[str]) -> None:
    hostile = "x\x1b[31m\u202e\x00y"
    with open_store() as store:
        add_item(
            store,
            "s:K-1",
            title=f"t{hostile}",
            last_report=json.dumps({"status": "blocked", "summary": f"{hostile}\nsecond\rthird"}),
            attention=json.dumps(
                [{"reason": "agent_failed", "detail": {"why": hostile}, "since": RECENT}]
            ),
            agent=json.dumps({"id": f"a{hostile}", "status": "live", "needs_attention": None}),
        )
        add_link(store, "s:K-1", "p1", url=f"https://host/o/r/pull/1{hostile}")
        add_pending(store, "s:K-1", summary=f"s{hostile}", expires="2026-12-14T10:00:00Z")  # golden
        add_event(store, "s:K-1", "pr_opened", f"k{hostile}", RECENT, reason=None)
    code, text, err = run(capsys, "show", "K-1", json_mode=False)
    assert code == 0 and err == ""
    for bad in ("\x1b", "\u202e", "\x00", "\r"):
        assert bad not in text
    assert "<U+001B>" in text and "<U+202E>" in text
    assert_golden("readside/show.txt", text)


def test_show_json_keeps_raw_values(capsys: pytest.CaptureFixture[str]) -> None:
    with open_store() as store:
        add_item(store, "s:K-1", title="a\x1b[2Jb")
    out = run(capsys, "show", "K-1")[1]
    assert out["title"] == "a\x1b[2Jb"


def test_show_pending_status_follows_the_clock(capsys: pytest.CaptureFixture[str]) -> None:
    with open_store() as store:
        add_item(store, "s:K-1")
        add_pending(store, "s:K-1", expires=durations.format_ts(NOW))
        add_pending(store, "s:K-1", "pd-dddddddd", expires="2026-12-07T12:00:01Z")
    records = run(capsys, "show", "K-1")[1]["pending_records"]
    assert [r["status"] for r in records] == ["open", "open"]  # not past expiry yet
    with open_store() as store:
        store.conn.execute("UPDATE pending SET expires = '2026-12-07T11:59:59Z'")
    records = run(capsys, "show", "K-1")[1]["pending_records"]
    assert [r["status"] for r in records] == ["expired", "expired"]


def test_a_corrupt_stored_value_is_a_state_error_not_a_crash(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with open_store() as store:
        add_item(store, "s:K-1", agent='"not an object"')
    code, out, _ = run(capsys, "show", "K-1")
    assert code == 1 and out["error"]["reason"] == "state_corrupt"


# --- export ---------------------------------------------------------------------------------------


def write_audit(count: int = 5) -> Path:
    with open_store():
        pass
    directory = state_path()
    for n in range(count):
        append_audit(
            directory,
            {
                "actor": "human:me",
                "decision_id": [],
                "attempt_id": "at-" + "a" * 15 + "abcdefg"[n],
                "target": "s:K-1",
                "action": "link",
                "inputs": {"work_id": "s:K-1", "pr_id": f"p{n}"},
                "result": "ok",
                "changed": True,
                "reason": None,
            },
            now=NOW.replace(hour=n),
        )
    return directory / "audit.jsonl"


def seqs(text: str) -> list[int]:
    return [json.loads(line)["seq"] for line in text.splitlines()]


def test_export_without_a_state_directory_is_empty_and_creates_nothing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, out, err = run(capsys, "export", json_mode=False)
    assert (code, out, err) == (0, "", "")
    assert not state_path().exists()


def test_export_prints_every_record_as_valid_json_lines(capsys: pytest.CaptureFixture[str]) -> None:
    write_audit()
    code, out, _ = run(capsys, "export", json_mode=False)
    assert code == 0 and seqs(out) == [1, 2, 3, 4, 5]
    for line in out.splitlines():
        validate_against("cli/export.json", json.loads(line))
    assert_golden("readside/export.jsonl", out)


def test_export_after_seq_and_since(capsys: pytest.CaptureFixture[str]) -> None:
    write_audit()
    assert seqs(run(capsys, "export", "--after-seq", "3", json_mode=False)[1]) == [4, 5]
    assert seqs(run(capsys, "export", "--after-seq", "0", json_mode=False)[1]) == [1, 2, 3, 4, 5]
    assert seqs(run(capsys, "export", "--after-seq", "5", json_mode=False)[1]) == []
    assert seqs(run(capsys, "export", "--since", "2026-12-07T02:00:00Z", json_mode=False)[1]) == [
        3,
        4,
        5,
    ]
    assert seqs(run(capsys, "export", "--since", "2026-12-07", json_mode=False)[1]) == [
        1,
        2,
        3,
        4,
        5,
    ]
    assert seqs(run(capsys, "export", "--since", "2026-12-08", json_mode=False)[1]) == []
    # an offset form and a duration (counted back from the fixed clock, 12:00)
    assert seqs(
        run(capsys, "export", "--since", "2026-12-07T05:00:00+03:00", json_mode=False)[1]
    ) == [3, 4, 5]
    assert seqs(run(capsys, "export", "--since", "2h", json_mode=False)[1]) == []
    assert seqs(run(capsys, "export", "--since", "10h", json_mode=False)[1]) == [3, 4, 5]
    both = run(
        capsys, "export", "--since", "2026-12-07T02:00:00Z", "--after-seq", "3", json_mode=False
    )
    assert seqs(both[1]) == [4, 5]


@pytest.mark.parametrize(
    "bad", ["yesterday", "2026-13-01", "2026-12-07T10:00:00", "1s", "-1h", "7", "", "1d "]
)
def test_export_invalid_since_is_a_usage_error(
    bad: str, capsys: pytest.CaptureFixture[str]
) -> None:
    write_audit(1)
    code, out, _ = run(capsys, "export", "--since", bad)
    assert code == 2 and out["error"]["code"] == "invalid_argument"


def test_export_negative_after_seq_is_a_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    assert run(capsys, "export", "--after-seq", "-1")[0] == 2


def test_export_tolerates_torn_lines_at_the_end_and_in_the_middle(
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = write_audit(3)
    good = path.read_bytes().splitlines()
    junk = [
        b'{"v":1,"seq":99,"ts":"2026-12-07T00:00:00Z","actor":"hu',  # torn
        b"[1,2,3]",
        b'"a string"',
        b"null",
        b"\xff\xfe not utf8",
        b'{"seq":"7","ts":"2026-12-07T00:00:00Z"}',  # seq is not an integer
        b'{"seq":true,"ts":"2026-12-07T00:00:00Z"}',
        b'{"seq":8}',  # no ts
        b'{"seq":9,"ts":"yesterday"}',
        b"",
        b"   ",
    ]
    path.write_bytes(b"\n".join([good[0], *junk, good[1], good[2], b'{"seq":4,"ts":"20']))
    code, out, err = run(capsys, "export", json_mode=False)
    assert code == 0 and err == ""
    assert seqs(out) == [1, 2, 3]


def test_export_skips_an_oversized_line_without_reading_it_all(
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = write_audit(2)
    lines = path.read_bytes().splitlines()
    huge = b'{"seq":50,"ts":"2026-12-07T00:00:00Z","x":"' + b"a" * 300_000 + b'"}'
    path.write_bytes(b"\n".join([lines[0], huge, lines[1]]) + b"\n")
    assert seqs(run(capsys, "export", json_mode=False)[1]) == [1, 2]


def test_export_reencodes_as_ascii(capsys: pytest.CaptureFixture[str]) -> None:
    path = write_audit(1)
    path.write_text(
        '{"v":1,"seq":1,"ts":"2026-12-07T00:00:00Z","note":"caf\u00e9 \u202e"}\n', encoding="utf-8"
    )
    out = run(capsys, "export", json_mode=False)[1]
    assert out.isascii() and "\\u202e" in out and json.loads(out)["note"] == "caf\u00e9 \u202e"


def test_export_to_a_new_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write_audit(3)
    target = tmp_path / "out.jsonl"
    code, out, _ = run(capsys, "export", "--to", str(target), json_mode=False)
    assert code == 0 and out == ""
    assert seqs(target.read_text()) == [1, 2, 3]
    assert (target.stat().st_mode & 0o777) == 0o600
    code, out, _ = run(capsys, "export", "--to", str(target))
    assert code == 2 and out["error"]["code"] == "invalid_argument"  # never overwrites
    assert seqs(target.read_text()) == [1, 2, 3]


def test_export_to_refuses_a_symbolic_link(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_audit(1)
    victim = tmp_path / "victim"
    victim.write_text("keep")
    link = tmp_path / "link"
    link.symlink_to(victim)
    assert run(capsys, "export", "--to", str(link))[0] == 2
    assert victim.read_text() == "keep"


def test_export_refuses_an_unsafe_audit_file(capsys: pytest.CaptureFixture[str]) -> None:
    path = write_audit(1)
    os.chmod(path, 0o664)
    code, out, _ = run(capsys, "export")
    assert code == 12 and out["error"]["reason"] == "unsafe_state_dir"
    os.chmod(path, 0o600)
    real = path.with_name("real")
    path.rename(real)
    path.symlink_to(real)
    code, out, _ = run(capsys, "export")
    assert code == 12 and out["error"]["reason"] == "unsafe_state_dir"


def test_export_does_not_create_or_change_the_audit_file(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with open_store():
        pass
    run(capsys, "export")
    assert not (state_path() / "audit.jsonl").exists()
    path = write_audit(2)
    before = path.read_bytes()
    run(capsys, "export", "--after-seq", "1")
    assert path.read_bytes() == before


# --- review fixes ---------------------------------------------------------------------------------


def test_export_to_leaves_no_file_when_the_audit_file_is_unsafe(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    os.chmod(write_audit(1), 0o664)
    target = tmp_path / "out.jsonl"
    code, out, _ = run(capsys, "export", "--to", str(target))
    assert code == 12 and out["error"]["reason"] == "unsafe_state_dir"
    assert not target.exists()


def test_export_to_removes_the_partial_file_when_a_write_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from ticket_work import readside

    write_audit(3)
    original = readside._encode_record
    calls = []

    def failing(record: dict[str, Any]) -> str:
        calls.append(1)
        if len(calls) == 2:
            raise OSError("injected")
        return original(record)

    monkeypatch.setattr(readside, "_encode_record", failing)
    target = tmp_path / "out.jsonl"
    code = run(capsys, "export", "--to", str(target), json_mode=False)[0]
    assert code != 0
    assert not target.exists()
    monkeypatch.setattr(readside, "_encode_record", original)
    assert run(capsys, "export", "--to", str(target), json_mode=False)[0] == 0
    assert seqs(target.read_text()) == [1, 2, 3]


@pytest.mark.parametrize(
    "bad",
    [
        "999999w",
        "0001-01-01T00:00:00+23:59",
        "9999-12-31T23:59:59-23:59",
        "12345m",
    ],
)
def test_export_since_out_of_range_is_a_usage_error(
    bad: str, capsys: pytest.CaptureFixture[str]
) -> None:
    write_audit(1)
    code, out, _ = run(capsys, "export", "--since", bad)
    assert code == 2 and out["error"]["code"] == "invalid_argument"


def test_export_skips_non_json_numbers(capsys: pytest.CaptureFixture[str]) -> None:
    path = write_audit(2)
    lines = path.read_bytes().splitlines()
    bad = [
        b'{"seq":50,"ts":"2026-12-07T00:00:00Z","x":NaN}',
        b'{"seq":51,"ts":"2026-12-07T00:00:00Z","x":Infinity}',
        b'{"seq":52,"ts":"2026-12-07T00:00:00Z","x":-Infinity}',
        b'{"seq":53,"ts":"2026-12-07T00:00:00Z","x":1e999}',
    ]
    path.write_bytes(b"\n".join([lines[0], *bad, lines[1]]) + b"\n")
    out = run(capsys, "export", json_mode=False)[1]
    assert seqs(out) == [1, 2]
    assert "NaN" not in out and "Infinity" not in out


def _line_of_size(seq: int, size: int) -> bytes:
    """One audit line of exactly ``size`` bytes including its newline."""
    head = b'{"seq":%d,"ts":"2026-12-07T00:00:00Z","x":"' % seq
    tail = b'"}\n'
    return head + b"a" * (size - len(head) - len(tail)) + tail


def test_export_line_cap_counts_the_newline(capsys: pytest.CaptureFixture[str]) -> None:
    from ticket_work.audit import MAX_RECORD_BYTES as cap

    path = write_audit(1)
    first = path.read_bytes()
    path.write_bytes(
        first
        + _line_of_size(20, cap)
        + _line_of_size(21, cap + 1)
        + _line_of_size(22, cap + 2)
        + _line_of_size(23, 3 * cap)
        + _line_of_size(24, cap - 1)
    )
    assert seqs(run(capsys, "export", json_mode=False)[1]) == [1, 20, 24]


def seed_null_columns() -> None:
    with open_store() as store:
        add_item(store, "s:K-1", board=None, repo=None, branch=None, base=None)


def test_a_null_column_gives_no_label_with_a_none_value(
    capsys: pytest.CaptureFixture[str],
) -> None:
    seed_null_columns()
    labels = run(capsys, "list")[1]["items"][0]["labels"]
    assert labels == ["ticket=K-1", "owner=ticket-work"]
    shown = run(capsys, "show", "K-1")[1]
    assert shown["labels"] == labels and "None" not in json.dumps(shown["labels"])
    assert run(capsys, "list", "--label", "repo=None")[1]["count"] == 0


def test_hostile_stored_values_stay_inside_the_closed_schemas(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with open_store() as store:
        add_item(store, "s:K-1", title="t" * 3000)
        add_link(
            store,
            "s:K-1",
            facts=json.dumps(
                {
                    "state": "open",
                    "draft": False,
                    "head_sha": None,
                    "head_ref": None,
                    "base_ref": None,
                    "is_fork": False,
                    "merged_head_sha": None,
                    "updated_at": None,
                    "activity_at": None,
                    "extra": "x",
                }
            ),
        )
        add_pending(store, "s:K-1", details=json.dumps({"unattended": True, "extra": {"a": 1}}))
    listed = run(capsys, "list")[1]
    validate_against("cli/list.json", listed)
    assert len(listed["items"][0]["title"]) == 1024
    shown = run(capsys, "show", "K-1")[1]
    validate_against("cli/show.json", shown)
    assert "extra" not in shown["links"][0]["facts"]
    assert shown["pending_records"][0]["details"] == {"unattended": True}


FULL_FACTS: dict[str, Any] = {
    "state": "open",
    "draft": False,
    "head_sha": None,
    "head_ref": None,
    "base_ref": None,
    "is_fork": False,
    "merged_head_sha": None,
    "updated_at": None,
    "activity_at": None,
}


def test_facts_with_a_wrongly_typed_value_read_as_no_facts(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with open_store() as store:
        add_item(store, "s:K-1")
        add_link(store, "s:K-1", facts=json.dumps({**FULL_FACTS, "head_sha": 123}))
    shown = run(capsys, "show", "K-1")[1]
    validate_against("cli/show.json", shown)
    assert shown["links"][0]["facts"] is None


def test_hostile_nested_details_are_projected_or_dropped(
    capsys: pytest.CaptureFixture[str],
) -> None:
    hostile = {
        "changes": [
            {"step": "s", "field": "f", "from": "a", "to": 3, "extra": "x"},
            {"step": 7, "field": "f", "from": None, "to": None},
            "junk",
        ],
        "unattended": "yes",
        "previous": {"status": "x", "sprint_ids": [1], "extra": 1},
        "intent": {"assign": True, "sprint_id": "3"},
        "attempt": -1,
        "hint": 5,
        "reason": "Not Snake",
        "plans": {"free": "form"},
    }
    with open_store() as store:
        add_item(store, "s:K-1")
        add_pending(store, "s:K-1", details=json.dumps(hostile))
    shown = run(capsys, "show", "K-1")[1]
    validate_against("cli/show.json", shown)
    assert shown["pending_records"][0]["details"] == {
        "changes": [{"step": "s", "field": "f", "from": "a", "to": 3}],
        "plans": {"free": "form"},
    }


def test_a_pending_record_without_an_expiry_reads_as_expired(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with open_store() as store:
        add_item(store, "s:K-1")
        add_pending(store, "s:K-1", expires=None)
    record = run(capsys, "show", "K-1")[1]["pending_records"][0]
    assert record["status"] == "expired" and record["expires"] == RECENT


def test_store_open_without_create_never_creates_the_database() -> None:
    from ticket_work.statedir import StateError
    from ticket_work.store import Store

    with open_store():
        pass
    (state_path() / "state.db").unlink()
    for suffix in ("-wal", "-shm"):
        (state_path() / ("state.db" + suffix)).unlink(missing_ok=True)
    with pytest.raises(StateError):
        Store.open("t", create=False)
    assert not (state_path() / "state.db").exists()
