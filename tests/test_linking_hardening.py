"""PR linking after review (docs/interface.md, PR linking, as implemented): claim verdicts that need
a clean answer, candidates, counting through a missing parent, the label, the unlink retry, the
race of two work items and the surviving mutants of the first implementation.

Every test runs against the fake siblings of the ``env`` fixture, whose ``bin`` directory is the
only ``PATH`` of the tools under test (never a real forgectl or agent-spawn)."""

from __future__ import annotations

import inspect
import json
from contextlib import contextmanager
from typing import Any, cast

import pytest

from tests import test_linking_sync
from tests.fakebin import tables
from tests.startfix import WORK_ID, StartEnv, sample
from tests.storefix import add_link
from tests.test_linkcmd import REF, active, run, show4, why
from tests.test_linking_sync import (
    BRANCH,
    EARLIER,
    HOST,
    REPO,
    claim_url,
    hooks,
    links,
    listed,
    prime,
    shown,
    stored_agent,
    sync,
    work,
)
from tests.test_sync_discovery import artifact, prs_doc, run_sync
from ticket_work import discovery, workstore
from ticket_work.discovery import DiscoveryState
from ticket_work.linking import Linker, Outcome, Work, normalize_ref, recompute_counts
from ticket_work.prlist import parse_item
from ticket_work.sync import Sync

env = test_linking_sync.env  # the fixture of the sync linking tests
MALLORY = {"id": "9", "is_bot": False, "login": "mallory"}
CHILD = "feat/demo-2-child"
PARENT = "feat/demo-2-parent"


def bare(env: StartEnv) -> Linker:
    """A linker for the writes that touch no lower tool (no agent is stored)."""
    return Linker(
        conn=env.store.conn,
        transaction=lambda: env.store.transaction(),
        gateway=cast(Any, None),
        forge=cast(Any, None),
        whoami=cast(Any, None),
        config={},
        actor="human:t",
        state_dir=env.state_dir,
    )


def stored_work(env: StartEnv) -> Work:
    row = workstore.load_item(env.store.conn, WORK_ID)
    assert row is not None
    return Work.from_row(row)


def facts(head: str | None, base: str | None, *, fork: bool | None = False) -> str:
    return json.dumps(
        {
            "state": "open",
            "draft": False,
            "head_sha": "a" * 40,
            "head_ref": head,
            "base_ref": base,
            "is_fork": fork,
            "merged_head_sha": None,
            "updated_at": "2026-12-07T11:00:00Z",
            "activity_at": "2026-12-07T11:00:00Z",
            "read_at": "2026-12-07T11:30:00Z",
        }
    )


def stored_claims(env: StartEnv) -> list[dict[str, Any]]:
    row = env.row()
    assert row is not None
    return json.loads(row["last_artifact"])["prs"]


def audits(env: StartEnv, action: str = "link") -> list[dict[str, Any]]:
    return [a for a in env.audit() if a["action"] == action]


# --- R1: a failed whoami is no verdict ------------------------------------------------------------


def test_a_failed_whoami_leaves_the_claim_unverified_and_the_next_run_links_it(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env, last_artifact=artifact(claim_url(4)))
    prime(env, shows={4: shown(4)})
    env.fakes.fail_exit("forgectl", 1, "whoami", nth=1, first=True)
    run_sync(env, capsys)
    assert [c["verdict"] for c in stored_claims(env)] == ["unverified"]
    row = env.row()
    assert row is not None and json.loads(row["rejected_claims"]) == [] and links(env) == {}
    sync(env, capsys)
    assert links(env)["PR_4"]["state"] == "linked"
    assert [c["verdict"] for c in stored_claims(env)] == ["linked"]


def test_a_definitive_answer_without_a_login_is_author_unknown(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env, last_artifact=artifact(claim_url(4)))
    env.fakes.respond("forgectl", "whoami", payload={"hosts": [], "errors": []}, first=True)
    prime(env, shows={4: shown(4)})
    sync(env, capsys)
    row = env.row()
    assert row is not None
    assert json.loads(row["rejected_claims"]) == [{"url": claim_url(4), "why": "author_unknown"}]


# --- R2: a stacked child is rejected only after a clean pass --------------------------------------


def test_a_failed_parent_show_leaves_the_stacked_child_unverified(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env, last_artifact=artifact(claim_url(4), claim_url(5)))
    env.fakes.respond("forgectl", "prs", payload=prs_doc())
    env.fakes.fail_exit("forgectl", 12, "show", argv_has=(f"{REPO}#4",))
    env.fakes.respond(
        "forgectl", "show", payload=shown(5, base={"ref": BRANCH}), argv_has=(f"{REPO}#5",)
    )
    code, _, _ = run_sync(env, capsys)
    assert code == 12 and links(env) == {}
    assert sorted(c["verdict"] for c in stored_claims(env)) == ["unverified", "unverified"]
    row = env.row()
    assert row is not None and json.loads(row["rejected_claims"]) == []
    env.fakes.respond("forgectl", "show", payload=shown(4), argv_has=(f"{REPO}#4",), first=True)
    sync(env, capsys)
    assert {r["state"] for r in links(env).values()} == {"linked"} and len(links(env)) == 2


def test_a_failed_show_of_a_listed_parent_leaves_the_claimed_child_unverified(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env, last_artifact=artifact(claim_url(2)))
    prime(env, listed(1, PARENT), shows={1: shown(1, PARENT), 2: shown(2, base={"ref": PARENT})})
    env.fakes.fail_exit("forgectl", 12, "show", argv_has=(f"{REPO}#1",), first=True)
    code, _, _ = run_sync(env, capsys)
    assert code == 12 and links(env) == {}
    assert [c["verdict"] for c in stored_claims(env)] == ["unverified"]
    row = env.row()
    assert row is not None and json.loads(row["rejected_claims"]) == []
    env.fakes.respond(
        "forgectl", "show", payload=shown(1, PARENT), argv_has=(f"{REPO}#1",), first=True
    )
    sync(env, capsys)
    assert {r["state"] for r in links(env).values()} == {"linked"} and len(links(env)) == 2


def test_a_claimed_child_of_a_parent_the_listing_links_in_the_same_run_links(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env, last_artifact=artifact(claim_url(2)))
    prime(
        env,
        listed(1, PARENT),
        shows={1: shown(1, PARENT), 2: shown(2, base={"ref": PARENT})},
    )
    sync(env, capsys)
    rows = links(env)
    assert (rows["PR_1"]["tier"], rows["PR_2"]["tier"]) == ("branch", "claimed")
    assert rows["PR_2"]["counts"] == 1
    assert [c["verdict"] for c in stored_claims(env)] == ["linked"]


def test_a_claim_whose_chain_never_resolves_is_rejected_after_a_clean_run(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env, last_artifact=artifact(claim_url(4)))
    prime(env, shows={4: shown(4, base={"ref": "release"})})
    sync(env, capsys)
    row = env.row()
    assert row is not None
    assert json.loads(row["rejected_claims"]) == [{"url": claim_url(4), "why": "base_chain"}]


# --- R3, R14: the label that cannot be added is skipped once --------------------------------------


def test_a_torn_down_agent_is_labelled_once_and_never_again(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env, agent=stored_agent())
    env.fakes.fail_exit("agent-spawn", 10, "label add")
    prime(env, listed(1), shows={1: shown(1)})
    for _ in range(3):
        sync(env, capsys)
    assert len(env.calls("agent-spawn", "label", "add")) == 1
    assert links(env)["PR_1"]["label_synced"] == 1
    assert len([a for a in audits(env) if a["result"] == "attempted"]) == 1


def test_a_label_value_outside_the_agent_spawn_grammar_is_skipped_without_a_call(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env, agent=stored_agent())
    add_link(
        env.store,
        WORK_ID,
        "PR_9",
        state="linked",
        counts=0,
        repo_display=REPO,
        url=f"{REPO}%7E#9",  # fits the reference grammar, not the label grammar
        label_synced=0,
        facts=facts(BRANCH, "main"),
    )
    env.store.conn.commit()
    prime(env)
    sync(env, capsys)
    sync(env, capsys)
    assert env.calls("agent-spawn", "label") == [] and audits(env) == []
    assert links(env)["PR_9"]["label_synced"] == 1


def test_the_fake_enforces_the_label_grammar() -> None:
    assert tables.LABEL_PAIR.fullmatch("pr=host.example/o/r#4") is not None
    assert tables.LABEL_PAIR.fullmatch("pr=host.example/o/r%7E#4") is None
    assert tables.LABEL_PAIR.fullmatch("pr=" + "a" * 257) is None


def test_a_failed_label_ends_the_audit_partial_with_the_reason(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env, agent=stored_agent())
    env.fakes.fail_exit("agent-spawn", 1, "label add")
    prime(env, listed(1), shows={1: shown(1)})
    run_sync(env, capsys)
    [first, last] = audits(env)[:2]
    assert first["result"] == "attempted"
    assert (last["result"], last["changed"], last["reason"]) == ("partial", True, "label_failed")


# --- R4: the dead parameter is gone ---------------------------------------------------------------


def test_link_has_no_promote_only_parameter() -> None:
    assert "promote_only" not in inspect.signature(Linker.link).parameters


# --- R5: a candidate is shown once per pass sequence ----------------------------------------------


def test_a_candidate_is_shown_once_unless_a_parent_linked_after_it(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env)
    # the list says created later, show says earlier: a candidate of the facts of show
    prime(
        env,
        listed(1),
        listed(2, "feat/demo-2-b", created_at="2026-12-07T10:35:00Z"),
        shows={1: shown(1), 2: shown(2, "feat/demo-2-b", created_at=EARLIER)},
    )
    sync(env, capsys)
    assert links(env)["PR_1"]["state"] == "linked" and links(env)["PR_2"]["state"] == "candidate"
    assert len([c for c in env.calls("forgectl", "show") if f"{REPO}#2" in c.argv]) == 1


# --- R6, R7: stale candidates ---------------------------------------------------------------------


def test_drop_candidate_says_whether_a_row_was_removed(env: StartEnv) -> None:
    work(env)
    add_link(env.store, WORK_ID, "PR_1", state="candidate", counts=0, url=f"{REPO}#1")
    env.store.conn.commit()
    linker = bare(env)
    assert linker.drop_candidate(WORK_ID, "PR_1") is True
    assert linker.drop_candidate(WORK_ID, "PR_1") is False


def candidate_run(env: StartEnv, state: DiscoveryState, *, linked_to: str | None = None) -> Outcome:
    work(env)
    add_link(env.store, WORK_ID, "PR_1", state="candidate", counts=0, url=f"{REPO}#1")
    if linked_to is not None:
        work(env, linked_to, branch="feat/other", phase="stopped")
        add_link(env.store, linked_to, "PR_1", state="linked", url=f"{REPO}#1")
    env.store.conn.commit()
    out = Outcome()
    bare(env)._drop_stale(stored_work(env), state, out)  # pyright: ignore[reportPrivateUsage]
    return out


def state_of(*items: dict[str, Any], complete: bool = True) -> DiscoveryState:
    return DiscoveryState(
        items={i.pr_id: i for i in (parse_item(x) for x in items)},
        complete={REPO} if complete else set(),
    )


def test_a_candidate_absent_from_a_complete_listing_is_dropped_and_the_run_changed(
    env: StartEnv,
) -> None:
    out = candidate_run(env, state_of())
    assert links(env) == {} and out.changed is True


def test_a_candidate_absent_from_an_incomplete_listing_stays(env: StartEnv) -> None:
    out = candidate_run(env, state_of(complete=False))
    assert links(env)["PR_1"]["state"] == "candidate" and out.changed is False


@pytest.mark.parametrize("state", ["merged", "closed"])
def test_a_candidate_whose_pull_request_is_over_is_dropped(env: StartEnv, state: str) -> None:
    candidate_run(env, state_of(listed(1, state=state)))
    assert links(env) == {}


def test_a_candidate_whose_pull_request_is_linked_elsewhere_is_dropped(env: StartEnv) -> None:
    candidate_run(env, state_of(listed(1)), linked_to="main:DEMO-3")
    assert links(env) == {}


def test_a_candidate_that_is_still_listed_open_stays(env: StartEnv) -> None:
    out = candidate_run(env, state_of(listed(1)))
    assert links(env)["PR_1"]["state"] == "candidate" and out.changed is False


def test_a_link_drops_the_competing_candidates_of_other_items(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env)
    work(env, "main:DEMO-3", branch="feat/other")
    add_link(env.store, "main:DEMO-3", "PR_1", state="candidate", counts=0, url=f"{REPO}#1")
    env.store.conn.commit()
    prime(env, listed(1), shows={1: shown(1)})
    sync(env, capsys)
    assert links(env)["PR_1"]["state"] == "linked" and links(env, "main:DEMO-3") == {}


# --- R8: a missing parent still serves its children -----------------------------------------------


def test_a_missing_parent_keeps_its_children_counting_and_its_own_count(env: StartEnv) -> None:
    work(env)
    add_link(
        env.store,
        WORK_ID,
        "PR_1",
        state="missing",
        counts=1,
        url=f"{REPO}#1",
        facts=facts(PARENT, "main"),
    )
    add_link(
        env.store,
        WORK_ID,
        "PR_2",
        state="linked",
        counts=0,
        url=f"{REPO}#2",
        facts=facts("x", PARENT),
    )
    env.store.conn.commit()
    recompute_counts(env.store.conn, WORK_ID)
    rows = links(env)
    assert (rows["PR_1"]["counts"], rows["PR_2"]["counts"]) == (1, 1)


def test_a_link_whose_fork_is_not_known_does_not_count(env: StartEnv) -> None:
    work(env)
    add_link(
        env.store,
        WORK_ID,
        "PR_1",
        state="linked",
        counts=1,
        url=f"{REPO}#1",
        facts=facts("x", "main", fork=None),
    )
    env.store.conn.commit()
    recompute_counts(env.store.conn, WORK_ID)
    assert links(env)["PR_1"]["counts"] == 0


# --- R9: the author is judged before the age and the chain ----------------------------------------


def test_another_authors_old_pull_request_is_no_candidate(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env)
    prime(
        env,
        listed(1),
        shows={1: shown(1, created_at=EARLIER, author=MALLORY)},
    )
    sync(env, capsys)
    assert links(env) == {}


def test_another_authors_pull_request_with_an_open_chain_is_no_candidate(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env)
    prime(env, listed(1), shows={1: shown(1, base={"ref": "release"}, author=MALLORY)})
    sync(env, capsys)
    assert links(env) == {}


def test_a_title_match_by_another_author_is_no_candidate(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env)
    prime(env, listed(1, "unrelated", title="Fixes DEMO-2.", author=MALLORY))
    sync(env, capsys)
    assert links(env) == {}


def test_an_ambiguous_branch_of_another_author_is_no_candidate(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env)
    work(env, "main:DEMO-3", branch="feat/other")
    prime(env, listed(1, "fix/demo-2-demo-3", author=MALLORY))
    sync(env, capsys)
    assert links(env) == {} and links(env, "main:DEMO-3") == {}


@pytest.mark.parametrize(
    "over",
    [{"created_at": EARLIER}, {"base": {"ref": "release"}}],
    ids=["before_start", "base_chain"],
)
def test_a_claim_of_another_author_is_author_not_me_before_the_age_and_the_chain(
    env: StartEnv, capsys: pytest.CaptureFixture[str], over: dict[str, Any]
) -> None:
    work(env, last_artifact=artifact(claim_url(4)))
    prime(env, shows={4: shown(4, author=MALLORY, **over)})
    sync(env, capsys)
    row = env.row()
    assert row is not None
    assert json.loads(row["rejected_claims"]) == [{"url": claim_url(4), "why": "author_not_me"}]


# --- R10: unlink always removes the label and sync retries ---------------------------------------


def test_a_failed_label_removal_is_retried_by_sync_until_it_works(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    active(env, agent=stored_agent())
    show4(env)
    run(env, capsys, "link", REF)
    env.fakes.fail_exit("agent-spawn", 1, "label remove", nth=1)
    code, out = run(env, capsys, "unlink", REF)
    assert code == 0 and out["ignored"] is True
    row = links(env)["PR_4"]
    assert (row["state"], row["label_synced"]) == ("ignored", 1)  # the marker stays
    assert audits(env, "unlink")[-1]["reason"] == "label_failed"
    sync(env, capsys)
    assert len(env.calls("agent-spawn", "label", "remove")) == 2
    assert links(env)["PR_4"]["label_synced"] == 0
    sync(env, capsys)
    assert len(env.calls("agent-spawn", "label", "remove")) == 2  # done: not asked again


def test_unlink_removes_the_label_even_when_the_link_was_never_marked_synced(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    active(env, agent=stored_agent())
    add_link(
        env.store,
        WORK_ID,
        "PR_4",
        state="linked",
        counts=1,
        label_synced=0,  # the crash between the label call and its record
        repo_display=REPO,
        url=REF,
        facts=facts(BRANCH, "main"),
    )
    env.store.conn.commit()
    code, _ = run(env, capsys, "unlink", REF)
    assert code == 0
    [remove] = env.calls("agent-spawn", "label", "remove")
    assert remove.argv[-1] == f"pr={REF}"
    assert links(env)["PR_4"]["label_synced"] == 0


# --- R11: the race of two work items --------------------------------------------------------------


def test_a_pull_request_linked_elsewhere_after_the_check_is_refused_in_the_transaction(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    active(env)
    active(env, "main:DEMO-3", branch="feat/other")
    add_link(env.store, "main:DEMO-3", "PR_4", state="linked", repo_display=REPO, url=REF)
    env.store.conn.commit()
    show4(env)
    real = Linker.linked_elsewhere

    def late(self: Linker, work_id: str, pr_id: str, conn: Any = None) -> bool:
        return real(self, work_id, pr_id, conn) if conn is not None else False  # the check lost

    monkeypatch.setattr(Linker, "linked_elsewhere", late)
    code, out = run(env, capsys, "link", REF)
    assert code == 20 and why(out) == "linked_elsewhere"
    assert links(env) == {} and hooks(env) == []
    assert (audits(env)[-1]["result"], audits(env)[-1]["changed"]) == ("failed", False)


# --- R12: nested paths -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("https://host.example/g/pull/7/-/merge_requests/3", "host.example/g/pull/7#3"),
        ("https://host.example/g/pull/7/pull/3", "host.example/g/pull/7#3"),
        (
            "https://host.example/g/merge_requests/2/-/merge_requests/9/",
            "host.example/g/merge_requests/2#9",
        ),
        ("https://host.example/org/repo/pull/4/", "host.example/org/repo#4"),
        ("https://host.example/org/repo/pull/4?files=1", "host.example/org/repo#4"),
        ("https://host.example/org/repo/pull/4/files", "host.example/org/repo#4"),
        ("https://host.example/org/repo/pull/4/commits", "host.example/org/repo#4"),
        ("https://host.example/org/repo/pull/4/checks", "host.example/org/repo#4"),
        ("https://host.example/org/repo/pull/4/files#diff-1", "host.example/org/repo#4"),
        ("https://host.example/org/repo/-/merge_requests/4/diffs", "host.example/org/repo#4"),
        ("https://host.example/org/repo/-/merge_requests/4/commits", "host.example/org/repo#4"),
        ("https://host.example/org/repo/-/merge_requests/4/pipelines", "host.example/org/repo#4"),
        ("https://host.example/org/repo/-/merge_requests/4/changes?x=1", "host.example/org/repo#4"),
        ("https://host.example/g/pull/7/pull/3/files", "host.example/g/pull/7#3"),
    ],
)
def test_normalize_ref_takes_the_number_of_the_last_segment(text: str, want: str) -> None:
    assert normalize_ref(text) == want


@pytest.mark.parametrize(
    "text",
    [
        "https://host.example/org/repo/pull/4/filesx",
        "https://host.example/org/repo/pull/4/files/extra",
        "https://host.example/org/repo/pull/4/other",
        "https://host.example/org/repo/pull/4x",
        "https://host.example/org/repo/pull/7/-/merge_requests/3/extra",
        "https://host.example/org/repo/pull/1?" + "q" * 2100,  # over 2048 characters
        "https://ho!st.example/org/repo/pull/1",  # outside the grammar after normalization
    ],
)
def test_normalize_ref_refuses_trailing_path_text_and_grammar_violations(text: str) -> None:
    assert normalize_ref(text) is None


# --- R13: persistent failures rotate to the end ---------------------------------------------------


def test_twenty_failing_claims_do_not_starve_a_later_one(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    failing = [claim_url(n) for n in range(10, 30)]
    work(env, last_artifact=artifact(*failing, claim_url(5)))
    env.fakes.respond("forgectl", "prs", payload=prs_doc())
    env.fakes.respond("forgectl", "show", payload=shown(5), argv_has=(f"{REPO}#5",))
    env.fakes.fail_exit("forgectl", 12, "show")
    run_sync(env, capsys)
    assert links(env) == {}
    assert stored_claims(env)[0]["url"] != failing[0]  # the failures went to the end
    run_sync(env, capsys)
    assert links(env)["PR_5"]["state"] == "linked"


# --- R15: the survivors of the mutation run -------------------------------------------------------


def test_a_claim_to_a_pull_request_whose_fork_state_is_unknown_is_a_fork(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env, last_artifact=artifact(claim_url(4)))
    doc = shown(4)
    doc["head"] = {**doc["head"], "is_fork": None}
    env.fakes.respond("forgectl", "prs", payload=prs_doc())
    env.fakes.respond("forgectl", "show", payload=doc, validate=False)
    sync(env, capsys)
    row = env.row()
    assert row is not None
    assert json.loads(row["rejected_claims"]) == [{"url": claim_url(4), "why": "fork"}]


def test_an_unknown_fork_state_is_never_a_chain_that_ends_at_the_base(env: StartEnv) -> None:
    work(env)
    item = parse_item(listed(1))
    object.__setattr__(item, "is_fork", None)
    assert bare(env).chain_ends_at_base(stored_work(env), item) is False
    object.__setattr__(item, "is_fork", False)
    assert bare(env).chain_ends_at_base(stored_work(env), item) is True


def test_a_pull_request_created_exactly_when_the_work_item_was_links(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env)
    row = env.row()
    assert row is not None
    at = row["created"]
    prime(env, listed(1, created_at=at), shows={1: shown(1, created_at=at)})
    sync(env, capsys)
    assert links(env)["PR_1"]["state"] == "linked"


def test_facts_that_name_two_items_stop_a_list_item_that_names_one(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env)
    work(env, "main:DEMO-3", branch="feat/other")
    prime(env, listed(1), shows={1: shown(1, "fix/demo-2-demo-3")})
    sync(env, capsys)
    assert links(env) == {} and links(env, "main:DEMO-3") == {}


def test_a_fork_in_the_listing_never_reaches_show(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env)
    fork = {"ref": BRANCH, "repo": REPO, "is_fork": True}
    prime(env, listed(1, head=fork), shows={1: shown(1)})
    sync(env, capsys)
    assert env.calls("forgectl", "show") == [] and links(env) == {}


def test_a_manual_link_of_a_parent_makes_the_stacked_child_count(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    active(env)
    add_link(
        env.store,
        WORK_ID,
        "PR_5",
        state="linked",
        counts=0,
        repo_display=REPO,
        url=f"{REPO}#5",
        facts=facts(CHILD, PARENT),
    )
    env.store.conn.commit()
    show4(env, head={"ref": PARENT, "repo": REPO, "is_fork": False}, base={"ref": "release"})
    code, _ = run(env, capsys, "link", REF)
    assert code == 0
    assert (links(env)["PR_4"]["counts"], links(env)["PR_5"]["counts"]) == (1, 1)


def test_at_most_twenty_claims_are_judged_per_run(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env, last_artifact=artifact(*[claim_url(n) for n in range(1, 22)]))
    env.fakes.respond("forgectl", "prs", payload=prs_doc())
    env.fakes.fail_exit("forgectl", 10, "show")
    sync(env, capsys)
    verdicts = [c["verdict"] for c in stored_claims(env)]
    assert verdicts.count("rejected") == 20 and verdicts.count("unverified") == 1
    assert len(env.calls("forgectl", "show")) == 20


def test_the_rejected_claims_stay_bounded_and_free_of_duplicates(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    old = [
        {"url": claim_url(n), "why": "not_found"} for n in range(100, 100 + discovery.MAX_REJECTED)
    ]
    work(
        env,
        last_artifact=artifact(claim_url(100), claim_url(4)),
        rejected_claims=json.dumps(old),
    )
    env.fakes.respond("forgectl", "prs", payload=prs_doc())
    env.fakes.fail_exit("forgectl", 10, "show")
    sync(env, capsys)
    row = env.row()
    assert row is not None and json.loads(row["rejected_claims"]) == old  # full: nothing added
    assert [c["verdict"] for c in stored_claims(env)] == ["rejected", "rejected"]


def test_a_known_rejected_url_is_not_stored_twice(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    known = [{"url": claim_url(4), "why": "not_found"}]
    work(env, last_artifact=artifact(claim_url(4)), rejected_claims=json.dumps(known))
    env.fakes.respond("forgectl", "prs", payload=prs_doc())
    env.fakes.fail_exit("forgectl", 10, "show")
    sync(env, capsys)
    row = env.row()
    assert row is not None and json.loads(row["rejected_claims"]) == known


def test_a_claim_on_an_unmapped_host_that_reaches_the_judge_never_reaches_show(
    env: StartEnv, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Sync, "_read_claims", lambda *a, **k: None)  # pyright: ignore[reportUnknownLambdaType]
    url = "https://evil.example/org/repo/pull/4"
    work(env, last_artifact=artifact(url))
    env.fakes.respond("forgectl", "prs", payload=prs_doc())
    sync(env, capsys)
    row = env.row()
    assert row is not None
    assert json.loads(row["rejected_claims"]) == [{"url": url, "why": "repo_not_mapped"}]
    assert env.calls("forgectl", "show") == []


@pytest.mark.parametrize(
    "over",
    [{"repo": "other.example/org/repo"}, {"number": 9, "pr": f"{REPO}#9"}],
    ids=["host", "number"],
)
def test_a_show_that_answers_another_host_or_number_rejects_the_claim(
    env: StartEnv, capsys: pytest.CaptureFixture[str], over: dict[str, Any]
) -> None:
    work(env, last_artifact=artifact(claim_url(4)))
    env.fakes.respond("forgectl", "prs", payload=prs_doc())
    env.fakes.respond("forgectl", "show", payload=shown(4, **over), validate=False)
    sync(env, capsys)
    row = env.row()
    assert row is not None
    assert json.loads(row["rejected_claims"]) == [{"url": claim_url(4), "why": "wrong_repo"}]


def test_whoami_is_asked_once_per_host_and_run(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env)
    prime(
        env,
        listed(1),
        listed(2, "feat/demo-2-b"),
        shows={1: shown(1), 2: shown(2, "feat/demo-2-b")},
    )
    sync(env, capsys)
    assert len(links(env)) == 2
    assert len(env.calls("forgectl", "whoami")) == 1


def whoami_doc(env: StartEnv, *entries: tuple[str, str]) -> None:
    base = sample("forgectl/whoami/github")
    shape = base["hosts"][1]
    hosts = [{**shape, "host": host, "login": login, "me": login} for host, login in entries]
    env.fakes.respond(
        "forgectl", "whoami", payload={**base, "hosts": hosts}, first=True, validate=False
    )


def test_two_whoami_entries_for_one_host_are_author_unknown(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env, last_artifact=artifact(claim_url(4)))
    whoami_doc(env, (HOST, "user-1"), (HOST, "user-2"))
    prime(env, shows={4: shown(4)})
    sync(env, capsys)
    row = env.row()
    assert row is not None
    assert json.loads(row["rejected_claims"]) == [{"url": claim_url(4), "why": "author_unknown"}]


def test_whoami_logins_of_other_hosts_are_not_the_user(
    env: StartEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    work(env, last_artifact=artifact(claim_url(4), claim_url(5)))
    whoami_doc(env, ("other.example", "mallory"), (HOST, "user-1"))
    prime(env, shows={4: shown(4), 5: shown(5, author=MALLORY)})
    sync(env, capsys)
    row = env.row()
    assert row is not None
    assert links(env)["PR_4"]["state"] == "linked" and "PR_5" not in links(env)
    assert json.loads(row["rejected_claims"]) == [{"url": claim_url(5), "why": "author_not_me"}]


def pr_item(n: int = 4) -> Any:
    return parse_item(shown(n))


def test_linking_a_linked_pull_request_again_changes_nothing(env: StartEnv) -> None:
    work(env)
    row = workstore.load_item(env.store.conn, WORK_ID)
    assert row is not None
    linker = bare(env)
    assert linker.link(row, pr_item(), tier="manual") == "linked"
    before = (links(env), env.outbox(), len(env.audit()))
    assert linker.link(row, pr_item(), tier="manual") == "unchanged"
    assert (links(env), env.outbox(), len(env.audit())) == before
    assert [h for h, _ in env.outbox()] == ["post-link"]


def test_a_failed_transaction_ends_the_audit_failed(env: StartEnv) -> None:
    work(env)
    row = workstore.load_item(env.store.conn, WORK_ID)
    assert row is not None
    linker = bare(env)

    @contextmanager
    def broken() -> Any:
        raise RuntimeError("store down")
        yield

    linker.transaction = broken
    with pytest.raises(RuntimeError):
        linker.link(row, pr_item(), tier="manual")
    assert [(a["result"], a["changed"]) for a in audits(env)] == [
        ("attempted", None),
        ("failed", False),
    ]
