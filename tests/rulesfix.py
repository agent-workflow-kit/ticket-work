"""Fixtures of the sync Rules tests: a work item in review with linked pull requests (stored
facts), the fakes primed for a quiet ``sync`` and helpers that read what a run recorded."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from tests.claimfix import entry, listing
from tests.fakes import FakeTools
from tests.helpers import isolated_env, validate_against
from tests.jobfix import AGENT, BRANCH, JOB, SETTINGS, add_job_item, job_object, show_doc
from tests.startfix import (
    INSTANCE,
    KEY,
    SHA_T,
    TRANSITION_STEPS,
    WORK_ID,
    StartEnv,
    make_env,
    plan_doc,
    result_doc,
    sample,
    ticket_doc,
)
from tests.storefix import add_link
from ticket_work import outbox
from ticket_work.cli import main

REPO = "host.example/org/repo"
SHA_C = "e" * 64
ARTIFACT_PR = "PR_1"

OPENED = "      pr_opened: {to: In Review, from: [In Progress], confirm: auto}\n"
MERGED = "      pr_merged: {to: Done, from: [In Review], confirm: auto}\n"
BOTH = OPENED + MERGED
READY = "      pr_ready: {to: Ready, from: [In Review], confirm: auto}\n"


@dataclass
class PR:
    """One linked pull request as the Read step stored it."""

    n: int
    state: str = "open"
    draft: bool = False
    head: str | None = None
    base: str = "main"
    merged_at: str | None = None
    counts: bool = True
    link_state: str = "linked"
    tier: str = "claimed"
    fork: bool = False
    extra: dict[str, Any] = field(default_factory=lambda: {})

    @property
    def pr_id(self) -> str:
        return f"PR_{self.n}"

    def facts(self) -> str:
        doc: dict[str, Any] = {
            "state": self.state,
            "draft": self.draft,
            "head_sha": f"{self.n:040x}",
            "head_ref": self.head or f"feature/p{self.n}",
            "base_ref": self.base,
            "is_fork": self.fork,
            "merged_head_sha": f"{self.n:040x}" if self.state == "merged" else None,
            "updated_at": "2026-12-07T11:00:00Z",
            "activity_at": "2026-12-07T11:00:00Z",
            "read_at": "2026-12-07T11:30:00Z",  # fresh: the clock of make_env is 12:00:00Z
        }
        if self.state == "merged":
            doc["merged_at"] = self.merged_at or "2026-12-07T11:00:00Z"
        doc.update(self.extra)
        return json.dumps(doc)


def rules_env(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    rules: str = BOTH,
    *,
    board_flags: str = "",
    extra: str = "",
) -> StartEnv:
    """The environment: a board with the ``rules`` (status-map lines, six spaces of indent)."""
    env = make_env(monkeypatch, fakes, tmp_path, board_extra=rules + board_flags, extra=extra)
    fakes.respond("ticket-queue", "claims", payload=listing(entry(KEY, holder=env.holder)))
    return env


def seed(
    env: StartEnv,
    prs: Sequence[PR] = (PR(1),),
    *,
    phase: str = "in_review",
    agent: bool = True,
    job_status: str = "done",
    artifact: bool = True,
    live: str = "In Progress",
    outcome: str | None = "done",
    **columns: Any,
) -> None:
    """A work item with its pull requests; the agent finished (``done`` with an artifact that
    names ``PR_1``), the job is over and the ticket reads ``live``."""
    entries = [{"url": f"{REPO}#1", "pr_id": ARTIFACT_PR, "verdict": "linked"}]
    add_job_item(
        env,
        phase=phase,
        job={"id": JOB, "status": job_status, "foreground": False},
        agent={"id": AGENT, "status": "parked", "needs_attention": None} if agent else None,
        last_artifact=(
            {"prs": entries, "branch": "feat/demo-2", "summary_sha256": "0" * 64}
            if artifact
            else None
        ),
        **columns,
    )
    for item in prs:
        add_link(
            env.store,
            WORK_ID,
            item.pr_id,
            repo_id="R_kgDOexample7",
            url=f"{REPO}#{item.n}",
            repo_display=REPO,
            state=item.link_state,
            tier=item.tier,
            counts=int(item.counts),
            label_synced=1,
            facts=item.facts(),
        )
    env.store.conn.commit()
    quiet(env, live=live, job_status=job_status, outcome=outcome, agent=agent)


def quiet(
    env: StartEnv,
    *,
    live: str = "In Progress",
    job_status: str = "done",
    outcome: str | None = "done",
    agent: bool = True,
) -> None:
    """The answers of a sync with nothing new to learn from the other tools."""
    f = env.fakes
    f.respond("jobsctl", "show", payload=job_object(job_status), first=True)
    if agent:
        agent_answer(env, outcome=outcome)
    f.respond("forgectl", "prs", payload=prs_empty())
    f.respond("ticketctl", "get", payload=ticket_doc(KEY, status=live), first=True)
    f.respond(
        "ticketctl",
        "transition",
        payload=plan_doc("transition", TRANSITION_STEPS, SHA_T),
        argv_has=("--dry-run",),
    )
    f.respond("ticketctl", "transition", payload=result_doc("transition"), argv_has=("--yes",))
    f.respond(
        "ticketctl",
        "comment",
        payload={**sample("ticketctl/plan/comment"), "plan_sha256": SHA_C, "key": KEY},
        argv_has=("--dry-run",),
    )
    f.respond("ticketctl", "comment", payload=sample("ticketctl/comment/ok"), argv_has=("--yes",))


def prs_empty() -> dict[str, Any]:
    doc = sample("forgectl/prs/github-open")
    return {**doc, "items": [], "complete": True}


def agent_answer(
    env: StartEnv,
    *,
    status: str = "parked",
    outcome: str | None = "done",
    attention: str | None = None,
    run: int = 1,
) -> None:
    """``agent-spawn show`` of the stored agent."""
    doc = show_doc(status="parked", park_reason="done", csession_id="cs-abcdefgh", attention=None)
    doc["agent"].update(
        {"status": status, "last_outcome": outcome, "needs_attention": attention, "run": run}
    )
    if outcome is None:
        doc["agent"].update({"last_end_reason": None})
    if status == "live":
        doc["agent"].update({"park_reason": None, "last_live_at": doc["agent"]["created"]})
        doc["session"] = {**(doc.get("session") or {}), "state": "idle"}
    env.fakes.respond("agent-spawn", "show", payload=doc, first=True)


def set_live(env: StartEnv, status: str) -> None:
    env.fakes.respond("ticketctl", "get", payload=ticket_doc(KEY, status=status), first=True)


def run_sync(
    env: StartEnv, capsys: pytest.CaptureFixture[str], *args: str, actor: str = "auto:cron"
) -> tuple[int, dict[str, Any], str]:
    code = main(env.args("sync", *args, actor=actor))
    captured = capsys.readouterr()
    out = json.loads(captured.out)
    validate_against("cli/sync.json", out)
    return code, out, captured.err


def sync_child(
    env: StartEnv, *args: str, actor: str = "auto:cron", timeout: float = 120
) -> subprocess.CompletedProcess[str]:
    """``sync`` as a child process with the crash fault armed (``fakes.crash``)."""
    child_env = {
        **isolated_env(env.tmp_path),
        "PATH": str(env.fakes.bin),
        "TICKET_WORK_INSTANCE": INSTANCE,
        "PYTHONPATH": str(Path(__file__).resolve().parent.parent / "src"),
        **env.fakes.child_env(),
    }
    return subprocess.run(
        [sys.executable, "-m", "ticket_work", *env.args("sync", *args, actor=actor)],
        env=child_env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def table(env: StartEnv, name: str) -> list[dict[str, Any]]:
    conn = sqlite3.connect(str(env.state_dir / "state.db"))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(f"SELECT * FROM {name} ORDER BY 1, 2, 3")]
    finally:
        conn.close()


def events(env: StartEnv) -> dict[tuple[str, str], tuple[str, str | None]]:
    """``(event, key) -> (outcome, reason)`` of the store (a reserved row has no outcome yet and
    is left out, as ``show`` leaves it out)."""
    return {
        (r["event"], r["event_key"]): (r["outcome"], r["reason"])
        for r in table(env, "events")
        if r["outcome"] is not None
    }


def outcomes(env: StartEnv) -> dict[str, tuple[str, str | None]]:
    """``event -> (outcome, reason)`` (the tests that have one key per event)."""
    return {r["event"]: (r["outcome"], r["reason"]) for r in table(env, "events") if r["outcome"]}


def item(env: StartEnv) -> dict[str, Any]:
    (row,) = [r for r in table(env, "work_items") if r["id"] == WORK_ID]
    return row


def attention(env: StartEnv) -> dict[str, Any]:
    return {e["reason"]: e["detail"] for e in json.loads(item(env)["attention"])}


def writes(env: StartEnv, command: str = "transition") -> list[Any]:
    return [c for c in env.calls("ticketctl", command) if "--yes" in c.argv]


def record_posts(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """Every outbox event enqueued from now on, as ``(hook, payload)``: a delivered row is
    deleted from the outbox, so the store cannot tell what was posted."""
    seen: list[tuple[str, dict[str, Any]]] = []
    original = outbox.enqueue

    def spy(conn: Any, hook: str, payload: Any, **kw: Any) -> str:
        seen.append((hook, dict(payload)))
        return original(conn, hook, payload, **kw)

    monkeypatch.setattr(outbox, "enqueue", spy)
    return seen


def hooks(
    seen: Sequence[tuple[str, dict[str, Any]]], name: str = "post-status"
) -> list[dict[str, Any]]:
    return [p for h, p in seen if h == name]


def sync_item(out: dict[str, Any]) -> dict[str, Any]:
    (entry_,) = [i for i in out["items"] if i["id"] == WORK_ID]
    return entry_


def sync_api(
    env: StartEnv,
    tty_path: str | None = None,
    *,
    actor: str = "human:t",
    yes: bool = False,
    timeout: float | None = None,
) -> Any:
    """``Sync`` in process as a human at a terminal (``tty_path``), without the CLI's own
    terminal check; returns its ``SyncOutput``."""
    from ticket_work import sync as sync_module
    from ticket_work.config import load_config
    from ticket_work.confirm import TtyConfirmation
    from ticket_work.gateway import Gateway
    from ticket_work.hooks import Hooks
    from ticket_work.start import new_services
    from ticket_work.store import Store

    config = load_config(env.cfg)
    gateway = Gateway.from_config(config.data)
    hooks_ = Hooks(gateway, config.data, cli_hooks=env.hooks, state_dir=env.state_dir)
    store = Store.open(INSTANCE)
    try:
        services = new_services(
            config=config,
            gateway=gateway,
            hooks=hooks_,
            actor=actor,
            tty=tty_path is not None,
            state_dir=env.state_dir,
            store=store,
            executable=("/usr/bin/ticket-work",),
        )
        if tty_path is not None:
            services.confirmation = TtyConfirmation(tty_path, timeout)
        output = sync_module.Sync(services, sync_module.SyncRequest(yes=yes)).run()
        validate_against("cli/sync.json", output.data)
        return output
    finally:
        store.close()


def add_second_item(env: StartEnv, key: str = "DEMO-3", *, prs: Sequence[PR] = (PR(31),)) -> str:
    """A second item in review (no agent: adoption finds none) with its own pull request, and the
    answers of the fakes for its key."""
    from tests.storefix import add_item

    work_id = f"main:{key}"
    add_item(
        env.store,
        work_id,
        board="main",
        phase="in_review",
        repo=REPO,
        branch=BRANCH.replace("demo-2", key.lower()),
        base="main",
        agent=None,
        job=None,
        run_token="tok0123456789abcdef0123",
        settings=json.dumps(SETTINGS),
        run_started_at="2026-12-07T10:00:00Z",
        cleanup_claim="held",
    )
    for item_ in prs:
        add_link(
            env.store,
            work_id,
            item_.pr_id,
            repo_id="R_kgDOexample7",
            url=f"{REPO}#{item_.n}",
            repo_display=REPO,
            state=item_.link_state,
            tier=item_.tier,
            counts=int(item_.counts),
            label_synced=1,
            facts=item_.facts(),
        )
    env.store.conn.commit()
    f = env.fakes
    f.respond(
        "ticketctl",
        "get",
        payload=ticket_doc(key, status="In Progress"),
        argv_has=(key,),
        first=True,
    )
    f.respond(
        "ticketctl",
        "transition",
        payload=plan_doc("transition", TRANSITION_STEPS, SHA_T, key=key),
        argv_has=(key, "--dry-run"),
        first=True,
    )
    f.respond(
        "ticketctl",
        "transition",
        payload=result_doc("transition", key=key),
        argv_has=(key, "--yes"),
        first=True,
    )
    f.respond("agent-spawn", "list", payload={"agents": []})
    f.respond(
        "ticket-queue",
        "claims",
        payload=listing(entry(KEY, holder=env.holder), entry(key, holder=env.holder)),
        first=True,
    )
    return work_id
