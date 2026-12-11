"""Linking by tier inside ``sync`` (docs/interface.md, PR linking): process tests against the fake
forgectl with hostile forge output."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from tests.claimfix import entry, listing
from tests.fakes import FakeTools
from tests.jobfix import AGENT
from tests.jobfix import show_doc as agent_show_doc
from tests.startfix import WORK_ID, StartEnv, make_env, sample
from tests.storefix import add_item, add_link
from tests.test_sync_discovery import (
    REPO,
    artifact,
    attention,
    pr,
    prs_doc,
    run_sync,
    show_doc,
)

HOST = REPO.split("/", 1)[0]
LATER = "2026-12-07T10:30:00Z"  # after the work item (10:00)
EARLIER = "2026-12-07T09:00:00Z"
BRANCH = "feat/demo-2"  # the recorded branch of the seeded item


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    made = make_env(monkeypatch, fakes, tmp_path)
    fakes.respond("ticket-queue", "claims", payload=listing(entry("DEMO-2", holder=made.holder)))
    whoami = copy.deepcopy(sample("forgectl/whoami/github"))
    whoami["hosts"] = [{**whoami["hosts"][1], "host": HOST, "login": "user-1", "me": "user-1"}]
    fakes.respond("forgectl", "whoami", payload=whoami)
    fakes.respond("agent-spawn", "show", payload=agent_show_doc())
    return made


def work(env: StartEnv, work_id: str = WORK_ID, **fields: Any) -> None:
    fields.setdefault("phase", "pending")  # Active, and no agent adoption to arrange
    add_item(
        env.store,
        work_id,
        cleanup_claim="released",
        repo=REPO,
        board="main",
        **fields,
    )
    env.store.conn.commit()


def _merge(default: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    merged = dict(default)
    for name, value in over.items():
        if isinstance(value, dict) and isinstance(default.get(name), dict):
            merged[name] = {**default[name], **value}
        else:
            merged[name] = value
    return merged


def listed(n: int, ref: str = BRANCH, **over: Any) -> dict[str, Any]:
    base_item = sample("forgectl/prs/github-open")["items"][0]
    fields: dict[str, Any] = {
        "created_at": LATER,
        "base": {"ref": "main"},
        "title": "A title",
        "head": {"ref": ref, "repo": REPO, "is_fork": False},
    }
    fields = _merge(fields, over)
    fields["head"] = {**base_item["head"], **fields["head"]}
    return pr(n, **fields)


def shown(n: int, ref: str = BRANCH, **over: Any) -> dict[str, Any]:
    base_doc = sample("forgectl/show/github-open")
    fields: dict[str, Any] = {
        "created_at": LATER,
        "base": {**base_doc["base"], "ref": "main"},
        "title": "A title",
        "head": {**base_doc["head"], "ref": ref, "repo": REPO, "is_fork": False},
    }
    fields = _merge(fields, over)
    return show_doc(n, **fields)


def prime(
    env: StartEnv, *items: dict[str, Any], shows: dict[int, dict[str, Any]] | None = None
) -> None:
    env.fakes.respond("forgectl", "prs", payload=prs_doc(*items), first=True)
    for n, doc in (shows or {}).items():
        env.fakes.respond("forgectl", "show", payload=doc, argv_has=(f"{REPO}#{n}",), first=True)


def stored_agent() -> str:
    return json.dumps({"id": AGENT, "status": "parked", "needs_attention": None})


def links(env: StartEnv, work_id: str = WORK_ID) -> dict[str, dict[str, Any]]:
    cur = env.store.conn.execute("SELECT * FROM links WHERE work_id = ?", (work_id,))
    names = [d[0] for d in cur.description]
    return {r[1]: dict(zip(names, r, strict=True)) for r in cur.fetchall()}


def hooks(env: StartEnv) -> list[tuple[str, dict[str, Any]]]:
    return env.outbox()


def sync(env: StartEnv, capsys: pytest.CaptureFixture[str], *args: str) -> dict[str, Any]:
    code, out, err = run_sync(env, capsys, *args)
    assert code == 0, err
    return out


# --- branch tier ----------------------------------------------------------------------------------


def test_the_recorded_branch_links_after_show_verified_the_facts(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env)
    prime(env, listed(1), shows={1: shown(1)})
    sync(env, capsys)
    row = links(env)["PR_1"]
    assert (row["state"], row["tier"], row["counts"], row["repo_display"]) == (
        "linked",
        "branch",
        1,
        REPO,
    )
    facts = json.loads(row["facts"])
    assert facts["head_ref"] == BRANCH and facts["base_ref"] == "main" and facts["is_fork"] is False
    assert env.fakes.violations() == []


def test_linking_is_idempotent_and_post_link_fires_once(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env)
    prime(env, listed(1), shows={1: shown(1)})
    sync(env, capsys)
    first = links(env)
    sync(env, capsys)
    sync(env, capsys)
    assert links(env) == first
    posted = [p for h, p in hooks(env) if h == "post-link"]
    assert len(posted) <= 1  # the delivery may have drained the row, but never a second one
    audit = (env.state_dir / "audit.jsonl").read_text(encoding="utf-8")
    assert audit.count('"result":"attempted"') == 1 and audit.count('"action":"link"') == 2


def test_post_link_payload_names_the_pull_request(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from ticket_work import outbox

    seen: list[tuple[str, dict[str, Any]]] = []
    real = outbox.enqueue

    def spy(conn: Any, hook: str, payload: Any, **kw: Any) -> str:
        seen.append((hook, dict(payload)))
        return real(conn, hook, payload, **kw)

    monkeypatch.setattr(outbox, "enqueue", spy)
    work(env)
    prime(env, listed(1), shows={1: shown(1)})
    sync(env, capsys)
    sync(env, capsys)
    post = [p for h, p in seen if h == "post-link"]
    assert len(post) == 1 and post[0]["change"] == "link" and post[0]["pr_ids"] == ["PR_1"]
    assert post[0]["key"] == "DEMO-2"


def test_a_token_in_the_branch_of_one_active_item_links(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env)
    prime(env, listed(1, "fix/demo-2-login"), shows={1: shown(1, "fix/demo-2-login")})
    sync(env, capsys)
    assert links(env)["PR_1"]["tier"] == "branch"


@pytest.mark.parametrize(
    "head", ["fix/demo-22", "fix/demo-2_x", "fix/x_demo-2", "fix/demo-2a", "fix/xdemo-2", "demo"]
)
def test_a_look_alike_key_links_nothing(
    env: StartEnv, capsys: pytest.CaptureFixture[str], head: str
) -> None:
    work(env)
    prime(env, listed(1, head, title="no key here"), shows={1: shown(1, head)})
    sync(env, capsys)
    assert links(env) == {} and env.calls("forgectl", "show") == []


def test_a_token_naming_two_active_items_links_to_neither_and_both_get_a_candidate(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env)
    work(env, "main:DEMO-3", branch="feat/other")
    prime(env, listed(1, "fix/demo-2-demo-3"), shows={1: shown(1, "fix/demo-2-demo-3")})
    sync(env, capsys)
    assert links(env)["PR_1"]["state"] == "candidate"
    assert links(env, "main:DEMO-3")["PR_1"]["state"] == "candidate"
    assert attention(env)["candidate_link"] == {"pr_ids": ["PR_1"]}
    assert env.calls("forgectl", "show") == []


def test_only_active_items_count_for_the_token(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env)
    add_item(
        env.store,
        "main:DEMO-3",
        phase="stopped",
        cleanup_claim="released",
        repo=REPO,
        board="main",
        branch="feat/other",
    )
    env.store.conn.commit()
    prime(env, listed(1, "fix/demo-2-demo-3"), shows={1: shown(1, "fix/demo-2-demo-3")})
    sync(env, capsys)
    assert links(env)["PR_1"]["state"] == "linked"


def test_the_exact_branch_belongs_to_its_item_even_when_the_name_has_another_key(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env, branch="feat/demo-2-and-demo-3")
    work(env, "main:DEMO-3", branch="feat/other")
    head = "feat/demo-2-and-demo-3"
    prime(env, listed(1, head), shows={1: shown(1, head)})
    sync(env, capsys)
    assert links(env)["PR_1"]["state"] == "linked" and links(env, "main:DEMO-3") == {}


def test_a_pull_request_of_another_authors_login_is_not_linked(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env)
    other = shown(1, author={"id": "9", "is_bot": False, "login": "mallory"})
    prime(env, listed(1), shows={1: other})
    sync(env, capsys)
    assert links(env) == {}


def test_an_unresolvable_login_links_nothing(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env)
    env.fakes.respond("forgectl", "whoami", payload={"hosts": [], "errors": []}, first=True)
    prime(env, listed(1), shows={1: shown(1)})
    sync(env, capsys)
    assert links(env) == {}


def test_a_look_alike_login_is_not_the_user(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env)
    other = shown(1, author={"id": "9", "is_bot": False, "login": "user-1x"})
    prime(env, listed(1), shows={1: other})
    sync(env, capsys)
    assert links(env) == {}


def test_a_fork_is_never_linked_by_an_automatic_tier(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env)
    prime(env, listed(1, head={"is_fork": True}))
    sync(env, capsys)
    assert links(env) == {} and env.calls("forgectl", "show") == []


def test_the_facts_of_show_decide_not_the_list_item(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env)
    lying = shown(1, base={"ref": "release"})
    prime(env, listed(1), shows={1: lying})
    sync(env, capsys)
    assert links(env)["PR_1"]["state"] == "candidate" or links(env) == {}
    assert all(r["state"] != "linked" for r in links(env).values())


def test_a_pull_request_in_another_repository_is_not_linked(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env)
    other = "host.example/org/other"
    prime(env, listed(2, "unrelated", title="no key"), pr(1, other, created_at=LATER))
    sync(env, capsys)
    assert links(env) == {}


def test_an_old_pull_request_with_the_branch_name_is_a_candidate_never_a_link(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env)
    old = listed(1, created_at=EARLIER)
    prime(env, old, shows={1: shown(1, created_at=EARLIER)})
    sync(env, capsys)
    assert links(env)["PR_1"]["state"] == "candidate"
    assert attention(env)["candidate_link"] == {"pr_ids": ["PR_1"]}
    assert env.calls("forgectl", "show") == []


def test_a_pull_request_with_no_usable_creation_time_is_a_candidate(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env)
    env.fakes.respond(
        "forgectl", "prs", payload=prs_doc(listed(1, created_at="not a time")), validate=False
    )
    sync(env, capsys)
    assert links(env)["PR_1"]["state"] == "candidate"


def test_an_unresolved_base_chain_is_a_candidate_and_links_once_the_parent_is_there(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env)
    child = listed(2, "feat/demo-2-child", base={"ref": BRANCH})
    prime(env, child)
    sync(env, capsys)
    assert links(env)["PR_2"]["state"] == "candidate"
    prime(
        env,
        listed(1),
        child,
        shows={1: shown(1), 2: shown(2, "feat/demo-2-child", base={"ref": BRANCH})},
    )
    sync(env, capsys)
    rows = links(env)
    assert rows["PR_1"]["state"] == rows["PR_2"]["state"] == "linked"
    assert rows["PR_2"]["counts"] == 1  # promoted from the candidate
    assert "candidate_link" not in attention(env)


def test_a_stack_listed_child_first_links_in_one_run(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env)
    child = listed(2, "feat/demo-2-child", base={"ref": BRANCH}, created_at="2026-12-07T10:40:00Z")
    prime(
        env,
        child,
        listed(1),
        shows={1: shown(1), 2: shown(2, "feat/demo-2-child", base={"ref": BRANCH})},
    )
    sync(env, capsys)
    assert {r["state"] for r in links(env).values()} == {"linked"} and len(links(env)) == 2


# --- title tier -----------------------------------------------------------------------------------


def test_a_key_only_in_the_title_is_a_candidate_with_one_attention_per_pull_request(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env)
    prime(env, listed(1, "unrelated", title="Fixes DEMO-2."))
    sync(env, capsys)
    row = links(env)["PR_1"]
    assert (row["state"], row["tier"], row["counts"]) == ("candidate", "title", 0)
    assert attention(env)["candidate_link"] == {"pr_ids": ["PR_1"]}
    sync(env, capsys)
    assert len(links(env)) == 1 and env.calls("forgectl", "show") == []


def test_a_candidate_whose_evidence_is_gone_is_dropped_and_its_attention_cleared(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env)
    prime(env, listed(1, "unrelated", title="Fixes DEMO-2."))
    sync(env, capsys)
    prime(env, listed(1, "unrelated", title="Renamed"))
    env.fakes.respond(
        "forgectl", "prs", payload=prs_doc(listed(1, "unrelated", title="Renamed")), first=True
    )
    sync(env, capsys)
    assert links(env) == {} and "candidate_link" not in attention(env)


@pytest.mark.parametrize("title", ["DEMO-22 x", "xDEMO-2", "DEMO-2_1", "demo2"])
def test_a_look_alike_key_in_the_title_is_nothing(
    env: StartEnv, capsys: pytest.CaptureFixture[str], title: str
) -> None:
    work(env)
    prime(env, listed(1, "unrelated", title=title))
    sync(env, capsys)
    assert links(env) == {}


def test_hostile_titles_and_branches_do_not_break_the_run(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env)
    evil = listed(1, "unrelated", title="\x1b[31m" + "A" * 100000 + " DEMO-2")
    weird = listed(2, "unrelated", title="K-1 ' OR 1=1 -- ; DEMO-2\u0000")
    prime(env, evil, weird)
    sync(env, capsys)
    rows = links(env)
    assert rows["PR_2"]["state"] == "candidate" and "PR_1" not in rows  # cut before the key


# --- ignored, elsewhere ---------------------------------------------------------------------------


def test_an_unlinked_pull_request_is_never_linked_again(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env)
    add_link(
        env.store, WORK_ID, "PR_1", state="ignored", counts=0, repo_display=REPO, url=f"{REPO}#1"
    )
    env.store.conn.commit()
    prime(env, listed(1), shows={1: shown(1)})
    sync(env, capsys)
    assert links(env)["PR_1"]["state"] == "ignored" and env.calls("forgectl", "show") == []


def test_a_pull_request_linked_elsewhere_is_never_linked_automatically(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env)
    work(env, "main:DEMO-3", branch="feat/demo-3", phase="stopped")
    add_link(env.store, "main:DEMO-3", "PR_1", state="linked", repo_display=REPO, url=f"{REPO}#1")
    env.store.conn.commit()
    prime(env, listed(1), shows={1: shown(1)})
    sync(env, capsys)
    assert links(env) == {}


def test_a_failing_show_does_not_block_the_other_pull_requests(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env)
    env.fakes.respond("forgectl", "prs", payload=prs_doc(listed(1), listed(2, "feat/demo-2-b")))
    env.fakes.respond(
        "forgectl", "show", payload=shown(2, "feat/demo-2-b"), argv_has=(f"{REPO}#2",)
    )
    env.fakes.fail_exit("forgectl", 12, "show", argv_has=(f"{REPO}#1",))
    code, out, _ = run_sync(env, capsys)
    assert code == 12
    assert links(env)["PR_2"]["state"] == "linked" and "PR_1" not in links(env)


def test_a_show_that_answers_another_pull_request_links_nothing(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env)
    prime(env, listed(1), shows={1: shown(9)})
    sync(env, capsys)
    assert links(env) == {}


def test_only_active_phases_link(env: StartEnv, capsys: pytest.CaptureFixture[str]) -> None:
    work(env, phase="stopped")
    prime(env, listed(1), shows={1: shown(1)})
    sync(env, capsys)
    assert links(env) == {}


def test_sync_for_one_key_links_with_every_active_item_of_the_repository_in_view(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env)
    work(env, "main:DEMO-3", branch="feat/other")
    prime(env, listed(1, "fix/demo-2-demo-3"), shows={1: shown(1, "fix/demo-2-demo-3")})
    sync(env, capsys, WORK_ID)
    assert links(env)["PR_1"]["state"] == "candidate"


# --- the claimed tier -----------------------------------------------------------------------------


def claim_url(n: int) -> str:
    return f"https://{HOST}/org/repo/pull/{n}"


def test_a_claim_links_after_show_and_the_entry_says_so(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env, last_artifact=artifact(claim_url(4)))
    prime(env, shows={4: shown(4)})
    sync(env, capsys)
    row = links(env)["PR_4"]
    assert (row["tier"], row["state"], row["counts"]) == ("claimed", "linked", 1)
    stored = json.loads(env.row()["last_artifact"])  # type: ignore[index]
    assert stored["prs"][0] == {"url": claim_url(4), "pr_id": "PR_4", "verdict": "linked"}
    before = dict(links(env))
    sync(env, capsys)
    assert links(env) == before


@pytest.mark.parametrize(
    ("over", "why"),
    [
        ({"created_at": EARLIER}, "before_start"),
        (
            {"head": {"ref": "feat/not-mine", "repo": REPO, "is_fork": False, "sha": "a" * 40}},
            "head_mismatch",
        ),
        ({"base": {"ref": "release"}}, "base_chain"),
        ({"author": {"id": "9", "is_bot": False, "login": "mallory"}}, "author_not_me"),
        ({"author": {"id": None, "is_bot": None, "login": None}}, "author_unknown"),
        ({"head": {"ref": BRANCH, "repo": REPO, "is_fork": True, "sha": "a" * 40}}, "fork"),
    ],
)
def test_a_claim_that_fails_the_tier_is_rejected_with_the_why(
    env: StartEnv, capsys: pytest.CaptureFixture[str], over: dict[str, Any], why: str
) -> None:
    work(env, last_artifact=artifact(claim_url(4)))
    prime(env, shows={4: shown(4, **over)})
    sync(env, capsys)
    row = env.row()
    assert row is not None and links(env) == {}
    assert json.loads(row["last_artifact"])["prs"][0]["verdict"] == "rejected"
    assert json.loads(row["rejected_claims"]) == [{"url": claim_url(4), "why": why}]
    before = env.calls("forgectl", "show")
    sync(env, capsys)
    assert env.calls("forgectl", "show") == before  # not judged again


def test_an_old_merged_pull_request_with_the_head_name_is_never_linked_by_the_claimed_tier(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env, last_artifact=artifact(claim_url(4)))
    old = shown(4, created_at=EARLIER, state="merged", merged_at="2026-12-01T00:00:00Z")
    prime(env, shows={4: old})
    sync(env, capsys)
    assert links(env) == {}


def test_a_claim_to_a_pull_request_in_another_repository_is_rejected(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env, last_artifact=artifact(claim_url(4)))
    other = "host.example/org/other"
    prime(env, shows={4: shown(4)})
    env.fakes.respond("forgectl", "show", payload=show_doc(4, other, created_at=LATER), first=True)
    sync(env, capsys)
    assert links(env) == {}
    assert "wrong_repo" in env.row()["rejected_claims"]  # type: ignore[index]


def test_a_claim_on_an_unmapped_host_never_reaches_forgectl(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env, last_artifact=artifact("https://evil.example/org/repo/pull/4"))
    prime(env)
    sync(env, capsys)
    assert env.calls("forgectl", "show") == [] and links(env) == {}


@pytest.mark.parametrize(
    "url",
    [
        f"https://{HOST}/org/repo/pull/4?x=1",
        f"https://{HOST}/org/repo/issues/4",
        f"https://{HOST}/org/../repo/pull/4",
        f"https://{HOST}@evil.example/org/repo/pull/4",
        f"https://{HOST}/org/repo/pull/4%0a",
    ],
)
def test_a_malformed_claim_url_is_never_passed_to_forgectl(
    env: StartEnv, capsys: pytest.CaptureFixture[str], url: str
) -> None:
    work(env, last_artifact=artifact(url))
    prime(env, shows={4: shown(4)})
    sync(env, capsys)
    for call in env.calls("forgectl", "show"):
        assert call.argv[-1] == f"{REPO}#4"  # only the normalized, query-free form
    assert all(r["state"] != "linked" or url.endswith("?x=1") for r in links(env).values())


def test_a_claim_for_a_pull_request_linked_elsewhere_is_rejected(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env, last_artifact=artifact(claim_url(4)))
    work(env, "main:DEMO-3", branch="feat/demo-3")
    add_link(env.store, "main:DEMO-3", "PR_4", state="linked", repo_display=REPO, url=f"{REPO}#4")
    env.store.conn.commit()
    prime(env, shows={4: shown(4)})
    sync(env, capsys)
    assert links(env) == {} and "linked_elsewhere" in env.row()["rejected_claims"]  # type: ignore[index]


def test_a_claim_of_an_ignored_pull_request_is_rejected(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env, last_artifact=artifact(claim_url(4)))
    add_link(
        env.store, WORK_ID, "PR_4", state="ignored", counts=0, repo_display=REPO, url=f"{REPO}#4"
    )
    env.store.conn.commit()
    prime(env, shows={4: shown(4)})
    sync(env, capsys)
    assert links(env)["PR_4"]["state"] == "ignored" and "ignored" in env.row()["rejected_claims"]  # type: ignore[index]


def test_a_failing_claim_does_not_block_the_next_claim_and_stays_unverified(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env, last_artifact=artifact(claim_url(4), claim_url(5)))
    env.fakes.respond("forgectl", "prs", payload=prs_doc())
    env.fakes.fail_exit("forgectl", 12, "show", argv_has=(f"{REPO}#4",))
    env.fakes.respond("forgectl", "show", payload=shown(5), argv_has=(f"{REPO}#5",))
    code, _, _ = run_sync(env, capsys)
    assert code == 12 and links(env)["PR_5"]["state"] == "linked"
    stored = json.loads(env.row()["last_artifact"])["prs"]  # type: ignore[index]
    # the entry whose call failed went to the end, so it cannot starve the claims behind it
    assert [p["verdict"] for p in stored] == ["linked", "unverified"]


def test_a_claim_and_the_branch_tier_for_one_pull_request_make_one_link(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env, last_artifact=artifact(claim_url(1)))
    prime(env, listed(1), shows={1: shown(1)})
    sync(env, capsys)
    assert len(links(env)) == 1
    assert json.loads(env.row()["last_artifact"])["prs"][0]["verdict"] == "linked"  # type: ignore[index]


# --- counts and attention -------------------------------------------------------------------------


def test_a_link_that_does_not_reach_the_base_does_not_count(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env)
    add_link(
        env.store,
        WORK_ID,
        "PR_1",
        state="linked",
        counts=1,
        repo_display=REPO,
        url=f"{REPO}#1",
        facts=json.dumps(
            {
                "state": "open",
                "draft": False,
                "head_sha": "a" * 40,
                "head_ref": "x",
                "base_ref": "release",
                "is_fork": False,
                "merged_head_sha": None,
                "updated_at": "2026-12-07T11:00:00Z",
                "activity_at": "2026-12-07T11:00:00Z",
                "read_at": "2026-12-07T11:30:00Z",
            }
        ),
    )
    env.store.conn.commit()
    prime(env)
    sync(env, capsys)
    assert links(env)["PR_1"]["counts"] == 0


def test_the_pr_label_is_added_once_to_the_stored_agent(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env, agent=stored_agent())
    prime(env, listed(1), shows={1: shown(1)})
    sync(env, capsys)
    sync(env, capsys)
    adds = env.calls("agent-spawn", "label", "add")
    assert len(adds) == 1 and adds[0].argv[-1] == f"pr={REPO}#1"
    assert links(env)["PR_1"]["label_synced"] == 1


def test_the_label_is_skipped_without_an_agent_and_added_later(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env)
    prime(env, listed(1), shows={1: shown(1)})
    sync(env, capsys)
    assert (
        env.calls("agent-spawn", "label", "add") == [] and links(env)["PR_1"]["label_synced"] == 0
    )
    with env.store.transaction() as conn:
        conn.execute(
            "UPDATE work_items SET agent = ? WHERE id = ?",
            (stored_agent(), WORK_ID),
        )
    sync(env, capsys)
    assert len(env.calls("agent-spawn", "label", "add")) == 1
    assert links(env)["PR_1"]["label_synced"] == 1


@pytest.mark.parametrize("ref", ["feat/demo-2\x1b[31m", "feat/d\u00e9mo-2", "feat/demo-2#x"])
def test_a_branch_outside_the_grammar_is_never_matched(
    env: StartEnv, capsys: pytest.CaptureFixture[str], ref: str
) -> None:
    work(env)
    env.fakes.respond("forgectl", "prs", payload=prs_doc(listed(1, ref, title="x")), validate=False)
    env.fakes.respond("forgectl", "show", payload=shown(1), first=True)
    run_sync(env, capsys)
    assert links(env) == {} and env.calls("forgectl", "show") == []


def test_a_merged_link_keeps_the_merge_time_for_the_landing_rule(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env)
    doc = copy.deepcopy(sample("forgectl/show/github-merged"))
    doc.update(
        {
            "pr": f"{REPO}#1",
            "pr_id": "PR_1",
            "number": 1,
            "repo": REPO,
            "url": f"https://{REPO}/pull/1",
            "created_at": LATER,
            "updated_at": "2026-12-07T11:40:00Z",
            "merged_at": "2026-12-07T11:30:00Z",
        }
    )
    doc["head"] = {**doc["head"], "ref": BRANCH, "repo": REPO, "is_fork": False}
    doc["base"] = {**doc["base"], "ref": "main"}
    doc["author"] = {"id": "1001", "is_bot": False, "login": "user-1"}
    prime(env, listed(1, state="merged"), shows={1: doc})
    sync(env, capsys)
    facts = json.loads(links(env)["PR_1"]["facts"])
    assert facts["state"] == "merged" and facts["merged_at"] == "2026-12-07T11:30:00Z"
