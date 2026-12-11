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
    assert verdicts[mine] == "unverified" and verdicts[theirs] == "rejected"
    rejected = json.loads(row["rejected_claims"])
    assert {"url": theirs, "why": "repo_not_mapped"} in rejected and len(rejected) == 2
    assert all(c.command != ("show",) for c in env.fakes.calls("forgectl"))  # TODO(#35) owns show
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
