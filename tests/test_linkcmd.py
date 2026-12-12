"""``link`` and ``unlink`` (docs/interface.md, link and unlink): refusals, idempotence, the
manual tier, ``--dry-run``, the label and ``post-link``."""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests import test_linking_sync
from tests.helpers import validate_against
from tests.startfix import WORK_ID, StartEnv
from tests.storefix import add_link
from tests.test_linking_sync import (
    BRANCH,
    EARLIER,
    HOST,
    REPO,
    links,
    listed,
    shown,
    stored_agent,
)
from tests.test_linking_sync import (
    work as _work,
)
from ticket_work import outbox
from ticket_work.cli import main

REF = f"{REPO}#4"
env = test_linking_sync.env  # the fixture of the sync linking tests


def active(env: StartEnv, work_id: str = WORK_ID, **fields: Any) -> None:
    """A work item in an Active phase that the commands accept."""
    fields.setdefault("phase", "working")
    _work(env, work_id, **fields)


def run(
    env: StartEnv,
    capsys: pytest.CaptureFixture[str],
    command: str,
    pr: str,
    *flags: str,
    actor: str = "human:t",
    key: str = "DEMO-2",
) -> tuple[int, dict[str, Any]]:
    code = main(env.args(command, *flags, key, pr, actor=actor))
    captured = capsys.readouterr()
    out = json.loads(captured.out or captured.err)
    validate_against(f"cli/{command}.json" if code == 0 else "cli/error.json", out)
    return code, out


def show4(env: StartEnv, **over: Any) -> None:
    env.fakes.respond("forgectl", "show", payload=shown(4, **over), first=True)


def why(out: dict[str, Any]) -> Any:
    return out["error"]["details"]["why"]


@pytest.fixture
def spy(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    seen: list[tuple[str, dict[str, Any]]] = []
    real = outbox.enqueue

    def record(conn: Any, hook: str, payload: Any, **kw: Any) -> str:
        seen.append((hook, dict(payload)))
        return real(conn, hook, payload, **kw)

    monkeypatch.setattr(outbox, "enqueue", record)
    return seen


# --- link -----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "form", [f"https://{HOST}/org/repo/pull/4", REF, f"https://{HOST}/org/repo/pull/4/"]
)
def test_link_accepts_a_url_and_the_short_reference(
    env: StartEnv,
    capsys: pytest.CaptureFixture[str],
    spy: list[tuple[str, dict[str, Any]]],
    form: str,
) -> None:
    active(env, agent=stored_agent())
    show4(env)
    code, out = run(env, capsys, "link", form)
    assert code == 0 and out["changed"] is True and out["promoted"] is False
    assert out["link"]["tier"] == "manual" and out["link"]["state"] == "linked"
    assert out["link"]["counts"] is True and out["dry_run"] is False
    row = links(env)["PR_4"]
    assert (row["tier"], row["state"], row["counts"]) == ("manual", "linked", 1)
    assert [p["change"] for h, p in spy if h == "post-link"] == ["link"]
    [add] = env.calls("agent-spawn", "label", "add")
    assert add.argv[-1] == f"pr={REF}"
    assert env.calls("ticketctl", "comment") == []  # link never posts a ticket comment
    assert env.fakes.violations() == []


def test_link_is_idempotent(
    env: StartEnv,
    capsys: pytest.CaptureFixture[str],
    spy: list[tuple[str, dict[str, Any]]],
) -> None:
    active(env)
    show4(env)
    run(env, capsys, "link", REF)
    before = (links(env), len(env.fakes.calls()))
    code, out = run(env, capsys, "link", f"https://{HOST}/org/repo/pull/4")
    assert code == 0 and out["changed"] is False and out["promoted"] is False
    assert (links(env), len(env.fakes.calls())) == before
    assert len([1 for h, _ in spy if h == "post-link"]) == 1


def test_a_manual_link_counts_and_links_whatever_the_base_chain(
    env: StartEnv,
    capsys: pytest.CaptureFixture[str],
) -> None:
    active(env)
    show4(env, base={"ref": "release"}, created_at=EARLIER)
    code, out = run(env, capsys, "link", REF)
    assert code == 0 and out["link"]["counts"] is True
    assert links(env)["PR_4"]["counts"] == 1


def test_link_promotes_a_candidate_and_clears_the_attention(
    env: StartEnv,
    capsys: pytest.CaptureFixture[str],
) -> None:
    active(env)
    env.fakes.respond(
        "forgectl",
        "prs",
        payload={
            "items": [listed(4, "x", title="DEMO-2")],
            "complete": True,
            "errors": [],
            "hosts_queried": [HOST],
            "rate_limit": None,
        },
        validate=False,
    )
    main(env.args("sync", actor="auto:cron"))
    capsys.readouterr()
    assert links(env)["PR_4"]["state"] == "candidate"
    show4(env)
    code, out = run(env, capsys, "link", REF)
    assert code == 0 and out["promoted"] is True and out["changed"] is True
    assert links(env)["PR_4"]["state"] == "linked" and links(env)["PR_4"]["tier"] == "manual"
    row = env.row()
    assert row is not None and "candidate_link" not in row["attention"]


@pytest.mark.parametrize(
    ("over", "reason"),
    [
        ({"author": {"id": "9", "is_bot": False, "login": "mallory"}}, "author_not_me"),
        ({"author": {"id": None, "is_bot": None, "login": None}}, "author_unknown"),
        ({"head": {"ref": BRANCH, "is_fork": True}}, "fork"),
    ],
)
def test_link_refuses_with_the_reason(
    env: StartEnv,
    capsys: pytest.CaptureFixture[str],
    over: dict[str, Any],
    reason: str,
) -> None:
    active(env)
    show4(env, **over)
    code, out = run(env, capsys, "link", REF)
    assert code == 20 and out["error"]["reason"] == "not_linkable" and why(out) == reason
    assert links(env) == {} and env.calls("agent-spawn", "label", "add") == []


def test_link_refuses_a_host_that_the_board_does_not_map_before_any_call(
    env: StartEnv,
    capsys: pytest.CaptureFixture[str],
) -> None:
    active(env)
    code, out = run(env, capsys, "link", "https://evil.example/org/repo/pull/4")
    assert code == 20 and why(out) == "repo_not_mapped"
    assert env.calls("forgectl", "show") == []


def test_link_refuses_another_repository_of_a_mapped_host(
    env: StartEnv,
    capsys: pytest.CaptureFixture[str],
) -> None:
    active(env)
    other = f"{HOST}/org/other"
    env.fakes.respond(
        "forgectl",
        "show",
        payload=shown(4, repo=other, pr=f"{other}#4", head={"repo": other}),
        first=True,
    )
    code, out = run(env, capsys, "link", f"{other}#4")
    assert code == 20 and why(out) == "repo_not_mapped"


def test_link_refuses_a_pull_request_linked_to_another_work_item(
    env: StartEnv,
    capsys: pytest.CaptureFixture[str],
) -> None:
    active(env)
    active(env, "main:DEMO-3", branch="feat/demo-3")
    add_link(env.store, "main:DEMO-3", "PR_4", state="linked", repo_display=REPO, url=REF)
    env.store.conn.commit()
    show4(env)
    code, out = run(env, capsys, "link", REF)
    assert code == 20 and why(out) == "linked_elsewhere"


def test_link_refuses_a_missing_pull_request(
    env: StartEnv,
    capsys: pytest.CaptureFixture[str],
) -> None:
    active(env)
    env.fakes.fail_error("forgectl", 10, "not_found", "gone", "show")
    code, out = run(env, capsys, "link", REF)
    assert code == 20 and why(out) == "not_found" and links(env) == {}


def test_link_refuses_an_answer_about_another_pull_request(
    env: StartEnv,
    capsys: pytest.CaptureFixture[str],
) -> None:
    active(env)
    env.fakes.respond("forgectl", "show", payload=shown(9), first=True)
    code, out = run(env, capsys, "link", REF)
    assert code == 20 and why(out) == "not_found" and links(env) == {}


@pytest.mark.parametrize("bad", ["-n", "--x", "a b", "", "host/x#", "x\ny", "h/o/r#1\x1b", "é/x#1"])
def test_link_refuses_a_value_that_is_no_reference_without_a_call(
    env: StartEnv,
    capsys: pytest.CaptureFixture[str],
    bad: str,
) -> None:
    active(env)
    code = main(env.args("link", "DEMO-2", "--", bad))
    capsys.readouterr()
    assert code == 2 and env.calls("forgectl", "show") == []


def test_link_needs_a_human(env: StartEnv, capsys: pytest.CaptureFixture[str]) -> None:
    active(env)
    code, out = run(env, capsys, "link", REF, actor="auto:cron")
    assert code == 2 and out["error"]["reason"] == "human_only"
    code, out = run(env, capsys, "unlink", REF, actor="auto:cron")
    assert code == 2 and out["error"]["reason"] == "human_only"
    assert env.fakes.calls() == []


@pytest.mark.parametrize("phase", ["pending", "applying"])
def test_link_and_unlink_are_not_active_in_pending_and_applying(
    env: StartEnv,
    capsys: pytest.CaptureFixture[str],
    phase: str,
) -> None:
    active(env, phase=phase)
    for command in ("link", "unlink"):
        code, out = run(env, capsys, command, REF)
        assert code == 20 and out["error"]["reason"] == "not_active"


def test_link_dry_run_writes_nothing(
    env: StartEnv,
    capsys: pytest.CaptureFixture[str],
    spy: list[tuple[str, dict[str, Any]]],
) -> None:
    active(env, agent=stored_agent())
    show4(env)
    code, out = run(env, capsys, "link", REF, "--dry-run")
    assert code == 0 and out["dry_run"] is True and out["changed"] is True
    assert links(env) == {} and spy == [] and env.calls("agent-spawn", "label", "add") == []
    assert not (env.state_dir / "audit.jsonl").exists()


def test_link_an_unknown_key_is_not_found(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out = run(env, capsys, "link", REF, key="ZZZ-9")
    assert code == 10


# --- unlink ---------------------------------------------------------------------------------------


def test_unlink_marks_the_pull_request_ignored_so_discovery_never_links_it_again(
    env: StartEnv,
    capsys: pytest.CaptureFixture[str],
    spy: list[tuple[str, dict[str, Any]]],
) -> None:
    active(env, agent=stored_agent())
    show4(env)
    run(env, capsys, "link", REF)
    code, out = run(env, capsys, "unlink", REF)
    assert code == 0 and out == {
        "work": WORK_ID,
        "pr_id": "PR_4",
        "changed": True,
        "ignored": True,
        "dry_run": False,
    }
    row = links(env)["PR_4"]
    assert (row["state"], row["counts"]) == ("ignored", 0)
    assert [p["change"] for h, p in spy if h == "post-link"] == ["link", "unlink"]
    [remove] = env.calls("agent-spawn", "label", "remove")
    assert remove.argv[-1] == f"pr={REF}"
    # sync never links it again, not even through the claimed tier or the branch tier
    env.fakes.respond(
        "forgectl",
        "prs",
        payload={
            "items": [listed(4)],
            "complete": True,
            "errors": [],
            "hosts_queried": [HOST],
            "rate_limit": None,
        },
        validate=False,
        first=True,
    )
    shows = len(env.calls("forgectl", "show"))
    main(env.args("sync", actor="auto:cron"))
    capsys.readouterr()
    assert links(env)["PR_4"]["state"] == "ignored" and len(env.calls("forgectl", "show")) == shows


def test_unlink_is_idempotent_and_an_unknown_link_changes_nothing(
    env: StartEnv,
    capsys: pytest.CaptureFixture[str],
    spy: list[tuple[str, dict[str, Any]]],
) -> None:
    active(env)
    code, out = run(env, capsys, "unlink", REF)
    assert code == 0 and out["changed"] is False and out["pr_id"] is None
    assert links(env) == {}
    show4(env)
    run(env, capsys, "link", REF)
    run(env, capsys, "unlink", REF)
    before = (links(env), len(spy))
    code, out = run(env, capsys, "unlink", REF)
    assert code == 0 and out["changed"] is False and out["ignored"] is True
    assert (links(env), len(spy)) == before


def test_unlink_of_a_candidate_ignores_it_and_clears_the_attention_without_a_hook(
    env: StartEnv,
    capsys: pytest.CaptureFixture[str],
    spy: list[tuple[str, dict[str, Any]]],
) -> None:
    active(env)
    env.fakes.respond(
        "forgectl",
        "prs",
        payload={
            "items": [listed(4, "x", title="DEMO-2")],
            "complete": True,
            "errors": [],
            "hosts_queried": [HOST],
            "rate_limit": None,
        },
        validate=False,
    )
    main(env.args("sync", actor="auto:cron"))
    capsys.readouterr()
    spy.clear()
    code, out = run(env, capsys, "unlink", "PR_4")
    assert code == 0 and out["changed"] is True
    assert links(env)["PR_4"]["state"] == "ignored"
    row = env.row()
    assert row is not None and "candidate_link" not in row["attention"]
    assert [h for h, _ in spy if h == "post-link"] == []


def test_unlink_dry_run_writes_nothing(
    env: StartEnv,
    capsys: pytest.CaptureFixture[str],
) -> None:
    active(env)
    show4(env)
    run(env, capsys, "link", REF)
    code, out = run(env, capsys, "unlink", REF, "--dry-run")
    assert code == 0 and out["changed"] is True and out["dry_run"] is True
    assert links(env)["PR_4"]["state"] == "linked"


def test_unlink_other_work_items_pull_request_is_unknown(
    env: StartEnv,
    capsys: pytest.CaptureFixture[str],
) -> None:
    active(env)
    active(env, "main:DEMO-3", branch="feat/demo-3")
    add_link(env.store, "main:DEMO-3", "PR_4", state="linked", repo_display=REPO, url=REF)
    env.store.conn.commit()
    code, out = run(env, capsys, "unlink", REF)
    assert code == 0 and out["changed"] is False
    assert links(env, "main:DEMO-3")["PR_4"]["state"] == "linked"
