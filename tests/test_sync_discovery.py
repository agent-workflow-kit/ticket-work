"""Sync steps 7 and 8: Discovery and Read (docs/interface.md, Discovery and read). Process tests
against the fake forgectl: cursors, incomplete listings, a missing and a renamed repository, the
idle signal, per-item isolation and hostile forge output."""

from __future__ import annotations

import copy
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from tests.claimfix import entry, listing
from tests.fakes import FakeTools
from tests.helpers import validate_against
from tests.startfix import WORK_ID, StartEnv, make_env, sample
from tests.storefix import add_item, add_link
from ticket_work.cli import main

REPO = "host.example/org/repo"
CURSOR_KEY = f"discovery_cursor:{REPO}"
CREATED = "2026-12-07T10:00:00Z"  # the work item's `created` (storefix.RECENT)


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    made = make_env(monkeypatch, fakes, tmp_path)
    fakes.respond("ticket-queue", "claims", payload=listing(entry("DEMO-2", holder=made.holder)))
    return made


def run_sync(
    env: StartEnv, capsys: pytest.CaptureFixture[str], *args: str
) -> tuple[int, dict[str, Any], str]:
    code = main(env.args("sync", *args, actor="auto:cron"))
    captured = capsys.readouterr()
    out = json.loads(captured.out)
    validate_against("cli/sync.json", out)
    return code, out, captured.err


def pr(n: int, repo: str = REPO, **over: Any) -> dict[str, Any]:
    base = copy.deepcopy(sample("forgectl/prs/github-open")["items"][0])
    base.update(
        {
            "pr": f"{repo}#{n}",
            "pr_id": f"PR_{n}",
            "number": n,
            "repo": repo,
            "url": f"https://{repo}/pull/{n}",
            "updated_at": "2026-12-07T11:00:00Z",
        }
    )
    base["head"] = {**base["head"], "repo": repo}
    base.update(over)
    return base


def prs_doc(*items: dict[str, Any], complete: bool = True) -> dict[str, Any]:
    doc = copy.deepcopy(sample("forgectl/prs/github-open"))
    doc["items"] = list(items)
    doc["complete"] = complete
    return doc


def show_doc(n: int, repo: str = REPO, **over: Any) -> dict[str, Any]:
    doc = copy.deepcopy(sample("forgectl/show/github-open"))
    doc.update(
        {
            "pr": f"{repo}#{n}",
            "pr_id": f"PR_{n}",
            "number": n,
            "repo": repo,
            "url": f"https://{repo}/pull/{n}",
            "updated_at": "2026-12-07T11:00:00Z",
        }
    )
    doc["head"] = {**doc["head"], "repo": repo}
    doc.update(over)
    return doc


def add_pending(env: StartEnv, work_id: str = WORK_ID, **fields: Any) -> None:
    add_item(
        env.store,
        work_id,
        phase="pending",
        cleanup_claim="released",
        repo=REPO,
        board="main",
        **fields,
    )
    env.store.conn.commit()


def link(env: StartEnv, n: int, work_id: str = WORK_ID, **fields: Any) -> None:
    row: dict[str, Any] = {
        "repo_id": "R_kgDOexample7",
        "url": f"{REPO}#{n}",
        "repo_display": REPO,
        "state": "linked",
        "counts": 1,
    }
    row.update(fields)
    add_link(env.store, work_id, f"PR_{n}", **row)
    env.store.conn.commit()


def facts_of(n: int, **over: Any) -> str:
    facts = {
        "state": "open",
        "draft": False,
        "head_sha": "3f8a1c0d5e7b9a2c4d6e8f0a1b3c5d7e9f0a1b2c",
        "head_ref": "feature/parser",
        "base_ref": "main",
        "is_fork": False,
        "merged_head_sha": None,
        "updated_at": "2026-12-07T11:00:00Z",
        "activity_at": "2026-12-07T11:00:00Z",
        "read_at": "2026-12-07T10:00:00Z",  # the clock of make_env is 2026-12-07T12:00:00Z
    }
    facts.update(over)
    return json.dumps(facts)


def cursor(env: StartEnv, repo: str = REPO) -> str | None:
    found = env.store.conn.execute(
        "SELECT value FROM meta WHERE key = ?", (f"discovery_cursor:{repo}",)
    ).fetchone()
    return None if found is None else str(found[0])


def link_row(env: StartEnv, n: int) -> dict[str, Any]:
    cur = env.store.conn.execute("SELECT * FROM links WHERE pr_id = ?", (f"PR_{n}",))
    names = [d[0] for d in cur.description]
    return dict(zip(names, cur.fetchone(), strict=True))


def forge_calls(env: StartEnv, command: str) -> list[Any]:
    return env.calls("forgectl", command)


def flag(call: Any, name: str) -> str | None:
    argv = list(call.argv)
    return argv[argv.index(name) + 1] if name in argv else None


def attention(env: StartEnv, work_id: str = WORK_ID) -> dict[str, Any]:
    row = env.row(work_id)
    assert row is not None
    return {e["reason"]: e["detail"] for e in json.loads(row["attention"])}


# --- discovery: the call and the cursor -----------------------------------------------------------


def test_discovery_lists_the_users_pull_requests_since_the_oldest_created_minus_the_overlap(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    env.fakes.respond(
        "forgectl", "prs", payload=prs_doc(pr(1), pr(2, updated_at="2026-12-07T11:30:00Z"))
    )
    code, _, _ = run_sync(env, capsys)
    assert code == 0
    [call] = forge_calls(env, "prs")
    assert flag(call, "--repo") == REPO and flag(call, "--author") == "me"
    assert flag(call, "--state") == "all" and flag(call, "--limit") == "1000"
    assert flag(call, "--updated-since") == "2026-12-07T09:00:00Z"  # created minus sync.overlap
    assert cursor(env) == "2026-12-07T11:30:00Z"  # the newest updated_at seen
    assert env.fakes.violations() == []


def test_the_next_run_starts_at_the_cursor_minus_the_overlap(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    env.fakes.respond("forgectl", "prs", payload=prs_doc(pr(1, updated_at="2026-12-07T11:30:00Z")))
    run_sync(env, capsys)
    run_sync(env, capsys)
    since = [flag(c, "--updated-since") for c in forge_calls(env, "prs")]
    assert since == ["2026-12-07T09:00:00Z", "2026-12-07T10:30:00Z"]


def test_a_cursor_never_moves_backwards(env: StartEnv, capsys: pytest.CaptureFixture[str]) -> None:
    add_pending(env)
    env.store.conn.execute(
        "INSERT INTO meta(key, value) VALUES (?, ?)", (CURSOR_KEY, "2026-12-07T11:59:00Z")
    )
    env.store.conn.commit()
    env.fakes.respond("forgectl", "prs", payload=prs_doc(pr(1, updated_at="2026-12-07T11:00:00Z")))
    run_sync(env, capsys)
    assert cursor(env) == "2026-12-07T11:59:00Z"


def test_sync_for_one_key_reads_the_cursor_and_stores_none(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    env.fakes.respond("forgectl", "prs", payload=prs_doc(pr(1)))
    code, _, _ = run_sync(env, capsys, WORK_ID)
    assert code == 0 and len(forge_calls(env, "prs")) == 1
    assert cursor(env) is None
    run_sync(env, capsys)  # a full sync stores it
    assert cursor(env) == "2026-12-07T11:00:00Z"


def test_a_dry_run_calls_nothing_and_stores_no_cursor(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    link(env, 1)
    code, out, _ = run_sync(env, capsys, "--dry-run")
    assert code == 0 and out["dry_run"] is True
    assert env.fakes.calls() == [] and cursor(env) is None


def test_a_corrupt_stored_cursor_is_ignored(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    env.store.conn.execute("INSERT INTO meta(key, value) VALUES (?, ?)", (CURSOR_KEY, "not a time"))
    env.store.conn.commit()
    env.fakes.respond("forgectl", "prs", payload=prs_doc(pr(1)))
    code, _, _ = run_sync(env, capsys)
    assert code == 0
    assert flag(forge_calls(env, "prs")[0], "--updated-since") == "2026-12-07T09:00:00Z"


def test_only_covered_items_are_discovered(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    for n, phase in enumerate(("failed", "merged")):
        add_item(
            env.store, f"main:X-{n}", phase=phase, cleanup_claim="released",
            cleanup_teardown="done", board="main", repo=REPO,
        )  # fmt: skip
    env.store.conn.commit()
    run_sync(env, capsys)
    assert forge_calls(env, "prs") == []


def test_a_merged_item_with_teardown_outstanding_is_discovered(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_item(
        env.store, "main:X-1", phase="merged", cleanup_claim="released",
        cleanup_teardown="pending", board="main", repo=REPO,
    )  # fmt: skip
    env.store.conn.commit()
    env.fakes.respond("forgectl", "prs", payload=prs_doc())
    run_sync(env, capsys)
    assert len(forge_calls(env, "prs")) == 1


# --- discovery: incomplete listings --------------------------------------------------------------


def test_an_incomplete_listing_is_rerun_split_by_state(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    env.fakes.respond("forgectl", "prs", payload=prs_doc(pr(1), complete=False), argv_has=("all",))
    env.fakes.respond("forgectl", "prs", payload=prs_doc(pr(1), pr(2, state="merged")))
    code, _, _ = run_sync(env, capsys)
    assert code == 0
    states = [flag(c, "--state") for c in forge_calls(env, "prs")]
    assert states == ["all", "open", "closed", "merged"]
    assert cursor(env) == "2026-12-07T11:00:00Z"  # the split listing was complete
    assert attention(env).get("sync_failed") is None


def test_a_listing_that_stays_incomplete_marks_the_items_and_keeps_the_cursor(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    add_pending(env, "main:DEMO-3")
    env.fakes.respond("forgectl", "prs", payload=prs_doc(pr(1), complete=False))
    code, out, err = run_sync(env, capsys)
    assert code == 12 and out["partial"] is True
    assert [flag(c, "--state") for c in forge_calls(env, "prs")] == [
        "all",
        "open",
        "closed",
        "merged",
    ]
    for work_id in (WORK_ID, "main:DEMO-3"):
        assert attention(env, work_id)["sync_failed"] == {"step": "discovery", "code": "incomplete"}
    assert cursor(env) is None
    assert json.loads(err)["error"]["code"] in ("lower_failed", "partial_results")


def test_the_cursor_is_kept_when_the_listing_stays_incomplete(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    env.store.conn.execute(
        "INSERT INTO meta(key, value) VALUES (?, ?)", (CURSOR_KEY, "2026-12-07T10:00:00Z")
    )
    env.store.conn.commit()
    env.fakes.respond("forgectl", "prs", payload=prs_doc(pr(1), complete=False))
    run_sync(env, capsys)
    assert cursor(env) == "2026-12-07T10:00:00Z"


def test_a_partial_results_answer_is_an_incomplete_listing(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    doc = prs_doc(pr(1), complete=False)
    doc["errors"] = [
        {
            "host": "host.example",
            "code": "network_error",
            "message": "unreachable",
            "retryable": True,
        }
    ]
    env.fakes.respond("forgectl", "prs", payload=doc, code=12, validate=False)
    code, _, _ = run_sync(env, capsys)
    assert code == 12 and cursor(env) is None
    assert attention(env)["sync_failed"]["step"] == "discovery"


def test_a_failed_listing_fails_only_its_items_and_the_run_goes_on(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    link(env, 1, facts=facts_of(1, state="merged"), url=f"{REPO}#1")
    env.fakes.fail_error("forgectl", 12, "network_error", "unreachable", "prs")
    code, out, _ = run_sync(env, capsys)
    assert code == 12
    assert attention(env)["sync_failed"] == {"step": "discovery", "code": "network_error"}
    assert cursor(env) is None
    assert any(e["step"] == "discovery" for e in out["errors"])


# --- the spike regression: empty is not absent ----------------------------------------------------


def test_a_missing_repository_with_exit_zero_empty_and_complete_marks_nothing_absent(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    link(env, 1, facts=facts_of(1, state="merged"))
    env.fakes.respond("forgectl", "prs", payload=prs_doc())  # exit 0, empty, complete: true
    for _ in range(2):
        code, _, _ = run_sync(env, capsys)
        assert code == 0
    row = link_row(env, 1)
    assert row["state"] == "linked"
    assert forge_calls(env, "show") == []  # merged and unchanged: no read, and never "absent"
    assert attention(env).get("sync_failed") is None
    assert cursor(env) is None  # nothing seen: no cursor is made up


def test_a_renamed_repository_is_found_through_show_and_the_host_wide_listing(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    old, new = "host.example/org/old-name", "host.example/org/new-name"
    add_pending(env)
    link(
        env,
        7,
        url=f"{old}#7",
        repo_display=old,
        facts=facts_of(7, updated_at="2026-12-01T00:00:00Z"),
    )
    env.fakes.respond("forgectl", "prs", payload=prs_doc())  # the per-repository calls: empty
    env.fakes.fail_error(
        "forgectl", 10, "not_found", "no such pull request", "show", argv_has=(f"{old}#7",)
    )
    env.fakes.respond(
        "forgectl", "prs", payload=prs_doc(pr(7, new)), argv_has=("--host",), first=True
    )
    env.fakes.respond("forgectl", "show", payload=show_doc(7, new), argv_has=(f"{new}#7",))
    code, _, _ = run_sync(env, capsys)
    assert code == 0
    row = link_row(env, 7)
    assert row["state"] == "linked" and row["url"] == f"{new}#7" and row["repo_display"] == new
    wide = [c for c in forge_calls(env, "prs") if "--host" in c.argv]
    assert len(wide) == 1 and flag(wide[0], "--author") == "me" and "--repo" not in wide[0].argv
    assert flag(wide[0], "--host") == "host.example"
    assert env.fakes.violations() == []


def test_a_gone_pull_request_is_marked_missing_once_per_show_exit_ten(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    link(env, 3, facts=facts_of(3, updated_at="2026-12-01T00:00:00Z"))
    env.fakes.respond("forgectl", "prs", payload=prs_doc())
    env.fakes.fail_error("forgectl", 10, "not_found", "gone", "show")
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and link_row(env, 3)["state"] == "missing"
    assert len([c for c in forge_calls(env, "prs") if "--host" in c.argv]) == 1
    # a missing link is read again every run and comes back when forgectl finds it
    env.fakes.respond("forgectl", "show", payload=show_doc(3), first=True)
    run_sync(env, capsys)
    assert link_row(env, 3)["state"] == "linked"


def test_a_host_wide_answer_with_the_same_repository_restores_nothing(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    link(env, 3, facts=facts_of(3, updated_at="2026-12-01T00:00:00Z"))
    env.fakes.respond("forgectl", "prs", payload=prs_doc(pr(3)))
    env.fakes.fail_error("forgectl", 10, "not_found", "gone", "show")
    run_sync(env, capsys)
    assert link_row(env, 3)["state"] == "missing"


# --- read -----------------------------------------------------------------------------------------


def test_a_changed_list_item_is_read_with_show_and_the_facts_are_stored(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    link(env, 1, facts=facts_of(1, updated_at="2026-12-07T10:00:00Z"))
    env.fakes.respond("forgectl", "prs", payload=prs_doc(pr(1)))  # updated_at moved
    env.fakes.respond("forgectl", "show", payload=show_doc(1, draft=True))
    code, _, _ = run_sync(env, capsys)
    assert code == 0
    [call] = forge_calls(env, "show")
    assert call.argv[-1] == f"{REPO}#1"
    facts = json.loads(link_row(env, 1)["facts"])
    assert facts["updated_at"] == "2026-12-07T11:00:00Z" and facts["draft"] is True
    assert facts["activity_at"] == "2026-12-07T11:00:00Z" and facts["is_fork"] is False
    validate_against_facts(facts)
    assert forge_calls(env, "snapshot") == []  # recently updated: no idle probe


def validate_against_facts(facts: dict[str, Any]) -> None:
    from tests.helpers import validate_def

    validate_def("link_facts", {k: v for k, v in facts.items() if k != "read_at"})


def test_an_unchanged_open_pull_request_is_read_again_only_after_the_reread_interval(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    link(env, 1, facts=facts_of(1, read_at="2026-12-07T11:59:00Z"))  # read a minute ago
    env.fakes.respond("forgectl", "prs", payload=prs_doc(pr(1)))
    env.fakes.respond("forgectl", "show", payload=show_doc(1))
    run_sync(env, capsys)
    assert forge_calls(env, "show") == []
    env.store.conn.execute(
        "UPDATE links SET facts = ?", (facts_of(1, read_at="2026-12-07T10:30:00Z"),)
    )
    env.store.conn.commit()
    run_sync(env, capsys)
    assert len(forge_calls(env, "show")) == 1


def test_a_converged_store_is_not_written_again(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    link(env, 1, facts=facts_of(1, state="merged", updated_at="2026-12-07T09:00:00Z"))
    env.fakes.respond(
        "forgectl", "prs", payload=prs_doc(pr(1, state="merged", updated_at="2026-12-07T09:00:00Z"))
    )
    env.fakes.respond("forgectl", "show", payload=show_doc(1))
    run_sync(env, capsys)
    before = dump(env)
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and dump(env) == before and forge_calls(env, "show") == []


def dump(env: StartEnv) -> dict[str, list[dict[str, Any]]]:
    conn = sqlite3.connect(str(env.state_dir / "state.db"))
    conn.row_factory = sqlite3.Row
    try:
        return {
            t: [dict(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1, 2").fetchall()]
            for t in ("work_items", "links", "meta", "events", "outbox")
        }
    finally:
        conn.close()


def test_the_read_never_calls_a_write_command(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    link(env, 1)
    env.fakes.respond("forgectl", "prs", payload=prs_doc(pr(1)))
    env.fakes.respond("forgectl", "show", payload=show_doc(1))
    run_sync(env, capsys)
    assert {c.command for c in env.fakes.calls("forgectl")} <= {("prs",), ("show",), ("snapshot",)}


def test_an_idle_open_pull_request_gets_its_activity_from_a_snapshot(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    link(
        env, 1, facts=facts_of(1, updated_at="2026-11-01T00:00:00Z", read_at="2026-12-01T00:00:00Z")
    )
    old = "2026-11-01T00:00:00Z"
    env.fakes.respond("forgectl", "prs", payload=prs_doc(pr(1, updated_at=old)))
    env.fakes.respond("forgectl", "show", payload=show_doc(1, updated_at=old))
    snap = copy.deepcopy(sample("forgectl/snapshot/github-open"))
    snap.update({"pr": f"{REPO}#1", "pr_id": "PR_1", "repo": REPO, "updated_at": old})
    snap["head"]["pushed_at"] = "2026-12-05T08:00:00Z"
    env.fakes.respond("forgectl", "snapshot", payload=snap)
    code, _, _ = run_sync(env, capsys)
    assert code == 0
    [call] = forge_calls(env, "snapshot")
    assert "--no-bodies" in call.argv and f"{REPO}#1" in call.argv
    facts = json.loads(link_row(env, 1)["facts"])
    assert facts["updated_at"] == old and facts["activity_at"] == "2026-12-05T08:00:00Z"


def test_a_pull_request_that_does_not_count_gets_no_idle_probe(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    link(
        env,
        1,
        counts=0,
        facts=facts_of(1, updated_at="2026-11-01T00:00:00Z", read_at="2026-12-01T00:00:00Z"),
    )
    env.fakes.respond("forgectl", "prs", payload=prs_doc())
    env.fakes.respond("forgectl", "show", payload=show_doc(1, updated_at="2026-11-01T00:00:00Z"))
    run_sync(env, capsys)
    assert forge_calls(env, "snapshot") == []
    assert json.loads(link_row(env, 1)["facts"])["activity_at"] == "2026-11-01T00:00:00Z"


def test_a_failed_snapshot_keeps_the_stored_activity_and_marks_the_item(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    link(
        env, 1,
        facts=facts_of(1, updated_at="2026-11-01T00:00:00Z", activity_at="2026-12-03T00:00:00Z",
                       read_at="2026-12-01T00:00:00Z"),
    )  # fmt: skip
    env.fakes.respond("forgectl", "prs", payload=prs_doc())
    env.fakes.respond("forgectl", "show", payload=show_doc(1, updated_at="2026-11-01T00:00:00Z"))
    env.fakes.fail_error("forgectl", 12, "network_error", "unreachable", "snapshot")
    code, _, _ = run_sync(env, capsys)
    assert code == 12
    assert json.loads(link_row(env, 1)["facts"])["activity_at"] == "2026-12-03T00:00:00Z"
    assert attention(env)["sync_failed"]["step"] == "read"


def test_one_failing_link_does_not_block_the_others(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    add_pending(env, "main:DEMO-3")
    link(env, 1, facts=facts_of(1, updated_at="2026-12-07T10:00:00Z"))
    link(env, 2, work_id="main:DEMO-3", facts=facts_of(2, updated_at="2026-12-07T10:00:00Z"))
    env.fakes.respond("forgectl", "prs", payload=prs_doc(pr(1), pr(2)))
    env.fakes.fail_error(
        "forgectl", 12, "network_error", "unreachable", "show", argv_has=(f"{REPO}#1",)
    )
    env.fakes.respond("forgectl", "show", payload=show_doc(2), argv_has=(f"{REPO}#2",))
    code, out, _ = run_sync(env, capsys)
    assert code == 12 and out["partial"] is True
    assert attention(env)["sync_failed"]["step"] == "read"
    assert "sync_failed" not in attention(env, "main:DEMO-3")
    assert json.loads(link_row(env, 2)["facts"])["updated_at"] == "2026-12-07T11:00:00Z"
    assert json.loads(link_row(env, 1)["facts"])["updated_at"] == "2026-12-07T10:00:00Z"
    # the next run, with the forge back, clears the mark
    env.fakes.respond("forgectl", "show", payload=show_doc(1), argv_has=(f"{REPO}#1",), first=True)
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and "sync_failed" not in attention(env)


def test_finished_items_keep_reading_their_links_when_covered(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_item(
        env.store, WORK_ID, phase="stopped", cleanup_claim="released", board="main", repo=REPO,
    )  # fmt: skip
    link(env, 1, facts=facts_of(1, updated_at="2026-12-07T10:00:00Z"))
    env.fakes.respond("forgectl", "prs", payload=prs_doc(pr(1)))
    env.fakes.respond("forgectl", "show", payload=show_doc(1))
    run_sync(env, capsys)
    assert len(forge_calls(env, "show")) == 1


def test_ignored_and_candidate_links_are_not_read(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    link(env, 1, state="ignored")
    link(env, 2, state="candidate")
    env.fakes.respond("forgectl", "prs", payload=prs_doc(pr(1), pr(2)))
    run_sync(env, capsys)
    assert forge_calls(env, "show") == []


# --- hostile forge output -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        {"pr_id": "a b"},
        {"state": "weird"},
        {"updated_at": "soon"},
        {"pr": "-x\nrm"},
        {"repo": "x;y"},
    ],
)
def test_a_malformed_list_item_fails_the_repository_and_keeps_the_cursor(
    env: StartEnv, capsys: pytest.CaptureFixture[str], bad: dict[str, Any]
) -> None:
    add_pending(env)
    env.fakes.respond("forgectl", "prs", payload=prs_doc(pr(1), pr(2, **bad)), validate=False)
    code, _, _ = run_sync(env, capsys)
    assert code == 12 and cursor(env) is None
    assert attention(env)["sync_failed"] == {"step": "discovery", "code": "bad_output"}


def test_list_items_of_other_repositories_are_not_trusted(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    link(
        env, 5, facts=facts_of(5, updated_at="2026-12-07T10:00:00Z", read_at="2026-12-07T11:59:00Z")
    )
    other = pr(5, "evil.example/x/y", updated_at="2026-12-08T00:00:00Z")
    env.fakes.respond("forgectl", "prs", payload=prs_doc(other))
    env.fakes.respond("forgectl", "show", payload=show_doc(5))
    run_sync(env, capsys)
    assert cursor(env) is None and forge_calls(env, "show") == []


def test_show_that_answers_for_another_pull_request_is_refused(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    link(env, 1, facts=facts_of(1, updated_at="2026-12-01T00:00:00Z"))
    env.fakes.respond("forgectl", "prs", payload=prs_doc())
    env.fakes.respond("forgectl", "show", payload=show_doc(9))  # PR_9, not PR_1
    code, _, _ = run_sync(env, capsys)
    assert code == 12
    assert json.loads(link_row(env, 1)["facts"])["updated_at"] == "2026-12-01T00:00:00Z"
    assert attention(env)["sync_failed"] == {"step": "read", "code": "bad_output"}


def test_show_with_a_hostile_state_changes_nothing(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    link(env, 1, facts=facts_of(1, updated_at="2026-12-01T00:00:00Z"))
    env.fakes.respond("forgectl", "prs", payload=prs_doc())
    env.fakes.respond("forgectl", "show", payload=show_doc(1, state="open\nmerged"), validate=False)
    before = link_row(env, 1)
    run_sync(env, capsys)
    assert link_row(env, 1) == before


@pytest.mark.parametrize("ref", ["-n", "--flag", "a b", "x\ny", "", "é/x#1", "a" * 2000])
def test_a_stored_reference_that_is_not_a_reference_is_never_passed_on(
    env: StartEnv, capsys: pytest.CaptureFixture[str], ref: str
) -> None:
    add_pending(env)
    link(env, 1, url=ref, facts=None)
    env.fakes.respond("forgectl", "prs", payload=prs_doc())
    code, _, _ = run_sync(env, capsys)
    assert code == 12 and forge_calls(env, "show") == []
    assert attention(env)["sync_failed"] == {"step": "read", "code": "bad_output"}


def test_huge_and_control_character_values_are_neither_stored_nor_echoed(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    link(env, 1, facts=facts_of(1, updated_at="2026-12-01T00:00:00Z"))
    env.fakes.respond("forgectl", "prs", payload=prs_doc())
    evil = show_doc(
        1, head={"ref": "x\x1b[31m" + "y" * 400, "sha": "zz", "is_fork": False, "repo": REPO}
    )
    env.fakes.respond("forgectl", "show", payload=evil, validate=False)
    code, out, err = run_sync(env, capsys)
    facts = json.loads(link_row(env, 1)["facts"])
    assert facts["head_ref"] is None and facts["head_sha"] is None
    assert "\x1b" not in json.dumps(out) + err and code == 0


# --- artifact claims ------------------------------------------------------------------------------


def artifact(*urls: str) -> str:
    return json.dumps(
        {
            "prs": [{"url": u, "pr_id": None, "verdict": "unverified"} for u in urls],
            "branch": "feat/demo-2-x",
            "summary_sha256": "a" * 64,
        }
    )


def test_an_artifact_claim_on_an_unmapped_host_is_rejected_without_a_forgectl_call(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    mine, theirs = (
        f"https://{REPO.split('/')[0]}/org/repo/pull/4",
        "https://evil.example/o/r/pull/4",
    )
    add_pending(
        env, last_artifact=artifact(mine, theirs, "https://HOST.example@evil.example/a/b/pull/1")
    )
    env.fakes.respond("forgectl", "prs", payload=prs_doc())
    code, _, _ = run_sync(env, capsys)
    assert code == 0
    row = env.row()
    assert row is not None
    verdicts = {p["url"]: p["verdict"] for p in json.loads(row["last_artifact"])["prs"]}
    assert verdicts[theirs] == "rejected"
    assert verdicts[mine] == "rejected"  # show (the default sample) is not the claimed pull request
    rejected = json.loads(row["rejected_claims"])
    assert {"url": theirs, "why": "repo_not_mapped"} in rejected and len(rejected) == 3
    # only the claim on the mapped host reached show, and only in the normalized form
    assert [c.argv[-1] for c in env.fakes.calls("forgectl") if c.command == ("show",)] == [
        f"{REPO}#4"
    ]
    before = dump(env)
    run_sync(env, capsys)
    assert dump(env) == before  # idempotent: a rejected claim is not judged again
    out = env.row()
    assert out is not None and "repo_not_mapped" in out["rejected_claims"]


# --- the host-wide call ---------------------------------------------------------------------------


def test_a_board_with_more_than_five_repositories_on_a_host_gets_one_host_wide_call(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    repos = [f"host.example/org/r{i}" for i in range(6)]
    rules = "\n".join(f"      - {{match: {{}}, repo: {r}, base: main}}" for r in repos)
    text = Path(env.cfg).read_text(encoding="utf-8")
    text = text.replace(f"      - {{match: {{}}, repo: {REPO}, base: main}}", rules)
    Path(env.cfg).write_text(text, encoding="utf-8")
    add_pending(env)
    env.fakes.respond(
        "forgectl",
        "prs",
        payload=prs_doc(
            pr(1, repos[0], updated_at="2026-12-07T11:10:00Z"),
            pr(2, repos[5], updated_at="2026-12-07T11:20:00Z"),
            pr(3, "host.example/org/other"),
        ),
    )
    code, _, _ = run_sync(env, capsys)
    assert code == 0
    [call] = forge_calls(env, "prs")
    assert flag(call, "--host") == "host.example" and "--repo" not in call.argv
    assert cursor(env, repos[0]) == "2026-12-07T11:10:00Z"
    assert cursor(env, repos[5]) == "2026-12-07T11:20:00Z"
    assert cursor(env, "host.example/org/other") is None  # not mapped: filtered out
    assert cursor(env, repos[1]) is None


def test_five_repositories_on_a_host_are_listed_one_by_one(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    repos = [f"host.example/org/r{i}" for i in range(5)]
    rules = "\n".join(f"      - {{match: {{}}, repo: {r}, base: main}}" for r in repos)
    text = Path(env.cfg).read_text(encoding="utf-8")
    Path(env.cfg).write_text(
        text.replace(f"      - {{match: {{}}, repo: {REPO}, base: main}}", rules), encoding="utf-8"
    )
    add_pending(env)
    env.fakes.respond("forgectl", "prs", payload=prs_doc())
    run_sync(env, capsys)
    assert sorted(flag(c, "--repo") or "" for c in forge_calls(env, "prs")) == sorted(repos)


# --- review round 1 (#34) -------------------------------------------------------------------------

NOW = "2026-12-07T12:00:00Z"  # the clock of make_env
OLD, NEW = "host.example/org/old-name", "host.example/org/new-name"


def wide_calls(env: StartEnv) -> list[Any]:
    return [c for c in forge_calls(env, "prs") if "--host" in c.argv]


def set_cursor(env: StartEnv, value: str, repo: str = REPO) -> None:
    env.store.conn.execute(
        "INSERT INTO meta(key, value) VALUES (?, ?)", (f"discovery_cursor:{repo}", value)
    )
    env.store.conn.commit()


def rename_setup(env: StartEnv, n: int = 7, updated_at: str = "2026-12-01T00:00:00Z") -> None:
    link(env, n, url=f"{OLD}#{n}", repo_display=OLD, facts=facts_of(n, updated_at=updated_at))
    env.fakes.respond("forgectl", "prs", payload=prs_doc())  # the per-repository calls: empty
    env.fakes.fail_error(
        "forgectl", 10, "not_found", "no such pull request", "show", argv_has=(f"{OLD}#{n}",)
    )


def test_r1_the_rename_lookup_starts_at_the_last_known_update_of_the_missing_link(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    set_cursor(env, "2026-12-07T11:30:00Z")  # newer than the idle renamed pull request
    rename_setup(env)
    renamed = pr(7, NEW, updated_at="2026-12-01T00:00:00Z")
    env.fakes.respond("forgectl", "prs", payload=prs_doc(renamed), argv_has=("--host",), first=True)
    env.fakes.respond("forgectl", "show", payload=show_doc(7, NEW), argv_has=(f"{NEW}#7",))
    code, _, _ = run_sync(env, capsys)
    assert code == 0
    [wide] = wide_calls(env)
    assert flag(wide, "--updated-since") == "2026-11-30T23:00:00Z"  # updated_at minus the overlap
    row = link_row(env, 7)
    assert row["state"] == "linked" and row["url"] == f"{NEW}#7"


def test_r1_with_several_missing_links_the_oldest_update_starts_the_one_lookup(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    set_cursor(env, "2026-12-07T11:30:00Z")
    rename_setup(env, 1, "2026-12-01T00:00:00Z")
    link(
        env, 2, url=f"{OLD}#2", repo_display=OLD, state="missing",
        facts=facts_of(2, updated_at="2026-11-15T00:00:00Z"),
    )  # fmt: skip
    env.fakes.fail_error(
        "forgectl", 10, "not_found", "gone", "show", argv_has=(f"{OLD}#2",), first=True
    )
    run_sync(env, capsys)
    [wide] = wide_calls(env)  # one lookup per host and run (R11)
    assert flag(wide, "--updated-since") == "2026-11-14T23:00:00Z"
    assert link_row(env, 1)["state"] == link_row(env, 2)["state"] == "missing"


def test_t1_the_lookup_starts_from_every_linked_link_of_the_host_not_only_missing_ones(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    set_cursor(env, "2026-12-07T11:30:00Z")
    rename_setup(env, 1, "2026-12-01T00:00:00Z")  # A, newer, read first
    link(
        env,
        2,
        url=f"{OLD}#2",
        repo_display=OLD,
        facts=facts_of(2, updated_at="2026-11-15T00:00:00Z"),
    )
    env.fakes.fail_error(
        "forgectl", 10, "not_found", "gone", "show", argv_has=(f"{OLD}#2",), first=True
    )
    items = [
        pr(1, NEW, updated_at="2026-12-01T00:00:00Z"),
        pr(2, NEW, updated_at="2026-11-15T00:00:00Z"),
    ]
    env.fakes.respond("forgectl", "prs", payload=prs_doc(*items), argv_has=("--host",), first=True)
    env.fakes.respond("forgectl", "show", payload=show_doc(1, NEW), argv_has=(f"{NEW}#1",))
    env.fakes.respond("forgectl", "show", payload=show_doc(2, NEW), argv_has=(f"{NEW}#2",))
    run_sync(env, capsys)
    [wide] = wide_calls(env)
    assert flag(wide, "--updated-since") == "2026-11-14T23:00:00Z"
    assert link_row(env, 1)["state"] == link_row(env, 2)["state"] == "linked"
    assert link_row(env, 2)["url"] == f"{NEW}#2"


def test_t2_a_pr_number_with_a_non_ascii_digit_is_refused(env: StartEnv) -> None:
    import dataclasses

    from ticket_work.discovery import DiscoveryState, Forge, Reader
    from ticket_work.prlist import parse_item

    add_pending(env)
    link(env, 1, facts=facts_of(1, updated_at="2026-12-01T00:00:00Z"))
    shown = dataclasses.replace(parse_item(show_doc(1)), pr=f"{REPO}#²")

    class Stub(Forge):
        def __init__(self) -> None:
            pass

        def show(self, ref: str) -> Any:
            return shown

    reports: list[Any] = []
    reader = Reader(
        config={}, conn=env.store.conn, forge=Stub(), state=DiscoveryState(),
        report=lambda *a, **k: reports.append(a),
    )  # fmt: skip
    [row] = reader.links(WORK_ID)
    stored: dict[str, Any] = {}
    reader.read_link(WORK_ID, row, lambda pr_id, changes: stored.update(changes))
    assert stored == {} and len(reports) == 1


def test_r2_the_read_hands_over_the_facts_stored_before_it(env: StartEnv) -> None:
    from ticket_work import durations
    from ticket_work.discovery import DiscoveryState, Forge, Reader
    from ticket_work.prlist import parse_item

    add_pending(env)
    link(env, 1, facts=facts_of(1, state="open", read_at="2026-12-01T00:00:00Z"))
    merged = parse_item(show_doc(1, state="merged", merged_head_sha="a" * 40))

    class Stub(Forge):
        def __init__(self) -> None:  # no gateway: only show is used
            pass

        def show(self, ref: str) -> Any:
            return merged

    reader = Reader(
        config={}, conn=env.store.conn, forge=Stub(), state=DiscoveryState(),
        report=lambda *a, **k: None,
    )  # fmt: skip
    stored: dict[str, Any] = {}
    [row] = reader.links(WORK_ID)
    assert durations.now() is not None
    reader.read_link(WORK_ID, row, lambda pr_id, changes: stored.update(changes))
    previous = reader.prev_facts["PR_1"]
    assert previous is not None and previous["state"] == "open"
    assert json.loads(stored["facts"])["state"] == "merged"


def test_r2_a_link_without_facts_hands_over_none(env: StartEnv) -> None:
    from ticket_work.discovery import DiscoveryState, Forge, Reader
    from ticket_work.prlist import parse_item

    add_pending(env)
    link(env, 1)
    shown = parse_item(show_doc(1))

    class Stub(Forge):
        def __init__(self) -> None:
            pass

        def show(self, ref: str) -> Any:
            return shown

    reader = Reader(
        config={}, conn=env.store.conn, forge=Stub(), state=DiscoveryState(),
        report=lambda *a, **k: None,
    )  # fmt: skip
    [row] = reader.links(WORK_ID)
    reader.read_link(WORK_ID, row, lambda pr_id, changes: None)
    assert reader.prev_facts == {"PR_1": None}


def test_r3_a_future_update_time_never_moves_the_cursor_past_now(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    env.fakes.respond(
        "forgectl", "prs", payload=prs_doc(pr(1, updated_at="2099-01-01T00:00:00Z"), pr(2))
    )
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and cursor(env) == NOW
    assert attention(env).get("sync_failed") is None


def test_r3_a_poisoned_stored_cursor_is_clamped_when_loaded(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    set_cursor(env, "2099-01-01T00:00:00Z")
    env.fakes.respond("forgectl", "prs", payload=prs_doc(pr(1)))
    run_sync(env, capsys)
    assert flag(forge_calls(env, "prs")[0], "--updated-since") == "2026-12-07T11:00:00Z"


def test_r3_a_list_item_before_1970_is_bad_output(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    env.fakes.respond(
        "forgectl", "prs", payload=prs_doc(pr(1, updated_at="0001-01-01T00:00:00Z")), validate=False
    )
    code, _, _ = run_sync(env, capsys)
    assert code == 12 and cursor(env) is None
    assert attention(env)["sync_failed"] == {"step": "discovery", "code": "bad_output"}


def test_r4_show_cannot_move_a_link_to_another_host(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    link(env, 1, facts=facts_of(1, updated_at="2026-12-01T00:00:00Z"))
    env.fakes.respond("forgectl", "prs", payload=prs_doc())
    env.fakes.respond("forgectl", "show", payload=show_doc(1, "evil.example/x/y"))
    before = link_row(env, 1)
    code, _, _ = run_sync(env, capsys)
    assert code == 12 and link_row(env, 1) == before
    assert attention(env)["sync_failed"] == {"step": "read", "code": "bad_output"}


def test_r4_show_whose_pr_is_not_its_repository_is_refused(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    link(env, 1, facts=facts_of(1, updated_at="2026-12-01T00:00:00Z"))
    env.fakes.respond("forgectl", "prs", payload=prs_doc())
    env.fakes.respond("forgectl", "show", payload=show_doc(1, pr="host.example/org/other#1"))
    before = link_row(env, 1)
    code, _, _ = run_sync(env, capsys)
    assert code == 12 and link_row(env, 1) == before


def test_r4_a_rename_to_another_host_is_refused(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    rename_setup(env)
    evil = "evil.example/org/new-name"
    env.fakes.respond(
        "forgectl", "prs", payload=prs_doc(pr(7, evil)), argv_has=("--host",), first=True
    )
    env.fakes.respond("forgectl", "show", payload=show_doc(7, evil), argv_has=(f"{evil}#7",))
    before = link_row(env, 7)
    code, _, _ = run_sync(env, capsys)
    assert code == 12 and link_row(env, 7) == before
    assert attention(env)["sync_failed"] == {"step": "read", "code": "bad_output"}
    assert not [c for c in forge_calls(env, "show") if c.argv[-1] == f"{evil}#7"]


def test_r4_a_second_show_on_another_host_is_refused(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    rename_setup(env)
    env.fakes.respond(
        "forgectl", "prs", payload=prs_doc(pr(7, NEW)), argv_has=("--host",), first=True
    )
    env.fakes.respond(
        "forgectl", "show", payload=show_doc(7, "evil.example/org/z"), argv_has=(f"{NEW}#7",)
    )
    before = link_row(env, 7)
    code, _, _ = run_sync(env, capsys)
    assert code == 12 and link_row(env, 7) == before


def test_r5_repositories_that_differ_in_case_are_still_linked_and_move_the_cursor(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    shouting = REPO.upper()
    env.fakes.respond(
        "forgectl",
        "prs",
        payload=prs_doc(pr(1, shouting, updated_at="2026-12-07T11:20:00Z")),
        validate=False,
    )
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and cursor(env) == "2026-12-07T11:20:00Z"


def test_r5_a_per_repository_call_that_lists_only_another_repository_fails(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    set_cursor(env, "2026-12-07T10:00:00Z")
    env.fakes.respond("forgectl", "prs", payload=prs_doc(pr(1, "host.example/org/other")))
    code, _, _ = run_sync(env, capsys)
    assert code == 12 and cursor(env) == "2026-12-07T10:00:00Z"
    assert attention(env)["sync_failed"] == {"step": "discovery", "code": "bad_output"}


def probe_setup(env: StartEnv) -> None:
    add_pending(env)
    link(
        env, 1, facts=facts_of(1, updated_at="2026-11-01T00:00:00Z", read_at="2026-12-07T10:00:00Z")
    )  # read two hours ago: due, and idle (updated a month ago)
    old = "2026-11-01T00:00:00Z"
    env.fakes.respond("forgectl", "prs", payload=prs_doc(pr(1, updated_at=old)))
    env.fakes.respond("forgectl", "show", payload=show_doc(1, updated_at=old))


def test_r6_a_failed_idle_probe_is_retried_until_it_succeeds(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    probe_setup(env)
    env.fakes.fail_error("forgectl", 12, "network_error", "unreachable", "snapshot")
    code, _, _ = run_sync(env, capsys)
    assert code == 12 and attention(env)["sync_failed"]["step"] == "read"
    assert json.loads(link_row(env, 1)["facts"])["read_at"] == "2026-12-07T10:00:00Z"
    code, _, _ = run_sync(env, capsys)
    assert code == 12 and len(forge_calls(env, "snapshot")) == 2  # the probe was retried
    assert attention(env)["sync_failed"]["step"] == "read"
    snap = copy.deepcopy(sample("forgectl/snapshot/github-open"))
    snap.update({"pr": f"{REPO}#1", "pr_id": "PR_1", "repo": REPO})
    env.fakes.respond("forgectl", "snapshot", payload=snap, first=True)
    code, _, _ = run_sync(env, capsys)
    assert code == 0 and "sync_failed" not in attention(env)
    assert json.loads(link_row(env, 1)["facts"])["read_at"] == NOW


def test_r6_a_failed_probe_on_a_link_without_facts_leaves_read_at_absent(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    link(env, 1)
    old = "2026-11-01T00:00:00Z"
    env.fakes.respond("forgectl", "prs", payload=prs_doc())
    env.fakes.respond("forgectl", "show", payload=show_doc(1, updated_at=old))
    env.fakes.fail_error("forgectl", 12, "network_error", "unreachable", "snapshot")
    run_sync(env, capsys)
    assert "read_at" not in json.loads(link_row(env, 1)["facts"])
    run_sync(env, capsys)
    assert len(forge_calls(env, "snapshot")) == 2


def test_r7_a_host_wide_group_with_a_repository_without_start_is_listed_from_the_beginning(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    repos = [f"host.example/org/r{i}" for i in range(6)]
    rules = "\n".join(f"      - {{match: {{}}, repo: {r}, base: main}}" for r in repos)
    text = Path(env.cfg).read_text(encoding="utf-8")
    text = text.replace(f"      - {{match: {{}}, repo: {REPO}, base: main}}", rules)
    Path(env.cfg).write_text(text, encoding="utf-8")
    add_pending(env, created="not a time")  # no `created` to start from
    for repo in repos[:5]:
        set_cursor(env, "2026-12-07T11:30:00Z", repo)
    env.fakes.respond("forgectl", "prs", payload=prs_doc())
    run_sync(env, capsys)
    [call] = forge_calls(env, "prs")
    assert flag(call, "--host") == "host.example" and "--updated-since" not in call.argv


def test_r9_a_missing_link_is_read_again_even_when_it_looks_merged_and_fresh(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    link(
        env, 1, state="missing",
        facts=facts_of(1, state="merged", read_at="2026-12-07T11:59:00Z"),
    )  # fmt: skip
    env.fakes.respond("forgectl", "prs", payload=prs_doc(pr(1, state="merged")), validate=False)
    env.fakes.respond("forgectl", "show", payload=show_doc(1, state="merged"), validate=False)
    run_sync(env, capsys)
    assert len(forge_calls(env, "show")) == 1 and link_row(env, 1)["state"] == "linked"


def test_r10_a_host_wide_answer_in_the_same_repository_costs_no_second_show(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    link(env, 3, facts=facts_of(3, updated_at="2026-12-01T00:00:00Z"))
    env.fakes.respond("forgectl", "prs", payload=prs_doc(pr(3)))
    env.fakes.fail_error("forgectl", 10, "not_found", "gone", "show")
    run_sync(env, capsys)
    assert link_row(env, 3)["state"] == "missing" and len(forge_calls(env, "show")) == 1


def wide_board(env: StartEnv, repos: list[str]) -> None:
    rules = "\n".join(f"      - {{match: {{}}, repo: {r}, base: main}}" for r in repos)
    text = Path(env.cfg).read_text(encoding="utf-8")
    text = text.replace(f"      - {{match: {{}}, repo: {REPO}, base: main}}", rules)
    Path(env.cfg).write_text(text, encoding="utf-8")


def test_r11_a_host_wide_group_starts_at_the_oldest_cursor(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    repos = [f"host.example/org/r{i}" for i in range(6)]
    wide_board(env, repos)
    add_pending(env)  # created 10:00 is the start of the repositories without a cursor
    set_cursor(env, "2026-12-07T11:30:00Z", repos[0])
    env.fakes.respond("forgectl", "prs", payload=prs_doc())
    run_sync(env, capsys)
    [call] = forge_calls(env, "prs")
    assert flag(call, "--updated-since") == "2026-12-07T09:00:00Z"


def test_r11_a_listing_failure_no_covered_item_uses_goes_to_the_run(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    other = "other.example/org/x"
    text = Path(env.cfg).read_text(encoding="utf-8")
    line = f"      - {{match: {{}}, repo: {REPO}, base: main}}"
    extra = f"      - {{match: {{}}, repo: {other}, base: main}}"
    Path(env.cfg).write_text(text.replace(line, f"{line}\n{extra}"), encoding="utf-8")
    add_pending(env)
    env.fakes.respond("forgectl", "prs", payload=prs_doc())
    env.fakes.fail_error(
        "forgectl", 12, "network_error", "unreachable", "prs", argv_has=(other,), first=True
    )
    code, out, _ = run_sync(env, capsys)
    assert code == 12
    errors = [e for e in out["errors"] if e["step"] == "discovery"]
    assert errors and all(e["work_id"] is None for e in errors)
    assert "sync_failed" not in attention(env)


def test_r12_exit_twelve_with_items_and_complete_true_is_still_incomplete(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    env.fakes.respond(
        "forgectl", "prs", payload=prs_doc(pr(1), complete=True), code=12, validate=False
    )
    code, _, _ = run_sync(env, capsys)
    assert code == 12 and cursor(env) is None
    assert [flag(c, "--state") for c in forge_calls(env, "prs")] == [
        "all",
        "open",
        "closed",
        "merged",
    ]
    assert attention(env)["sync_failed"] == {"step": "discovery", "code": "incomplete"}


def test_r13_a_snapshot_older_than_updated_at_keeps_updated_at_as_activity(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    probe_setup(env)
    snap = copy.deepcopy(sample("forgectl/snapshot/github-open"))
    snap.update({"pr": f"{REPO}#1", "pr_id": "PR_1", "repo": REPO})
    snap["head"]["pushed_at"] = "2026-10-01T08:00:00Z"
    env.fakes.respond("forgectl", "snapshot", payload=snap)
    run_sync(env, capsys)
    assert json.loads(link_row(env, 1)["facts"])["activity_at"] == "2026-11-01T00:00:00Z"


def test_r13_a_rename_whose_second_show_is_gone_rewrites_nothing(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    rename_setup(env)
    env.fakes.respond(
        "forgectl", "prs", payload=prs_doc(pr(7, NEW)), argv_has=("--host",), first=True
    )
    env.fakes.fail_error(
        "forgectl", 10, "not_found", "gone", "show", argv_has=(f"{NEW}#7",), first=True
    )
    run_sync(env, capsys)
    row = link_row(env, 7)
    assert row["state"] == "missing" and row["url"] == f"{OLD}#7"
    assert row["repo_display"] == OLD and row["repo_id"] == "R_kgDOexample7"


@pytest.mark.parametrize("field_name", ["head_sha", "draft"])
def test_r13_a_change_of_one_listed_field_alone_makes_the_link_due(
    env: StartEnv, capsys: pytest.CaptureFixture[str], field_name: str
) -> None:
    add_pending(env)
    link(env, 1, facts=facts_of(1, read_at="2026-12-07T11:59:00Z"))
    changed = {"head_sha": {"head": {**pr(1)["head"], "sha": "b" * 40}}, "draft": {"draft": True}}
    env.fakes.respond("forgectl", "prs", payload=prs_doc(pr(1, **changed[field_name])))
    env.fakes.respond("forgectl", "show", payload=show_doc(1))
    run_sync(env, capsys)
    assert len(forge_calls(env, "show")) == 1


def test_r14_a_link_read_exactly_the_reread_interval_ago_is_due(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    add_pending(env)
    link(env, 1, facts=facts_of(1, read_at="2026-12-07T11:00:00Z"))
    env.fakes.respond("forgectl", "prs", payload=prs_doc(pr(1)))
    env.fakes.respond("forgectl", "show", payload=show_doc(1))
    run_sync(env, capsys)
    assert len(forge_calls(env, "show")) == 1
