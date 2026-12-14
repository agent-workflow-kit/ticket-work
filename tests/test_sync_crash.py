"""Crash windows of ``sync``, as process tests: a child ``ticket-work sync`` is killed (SIGKILL)
just before or after one call to a sibling, and a later run converges without repeating a write
that landed; a run over the converged store changes nothing. Two syncs at once do not corrupt the
store (docs/interface.md, Sync order, Concurrency)."""

from __future__ import annotations

import json
import signal
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from tests.claimfix import claim_answer, entry, listing
from tests.fakes import FakeTools
from tests.jobfix import JOB, add_job_item, child_cli, job_object, run_entry, show_doc
from tests.repairfix import no_agent, seed_applying, stored_agent
from tests.restorefix import FIELDS, live, revert_plans
from tests.startfix import KEY, ME, StartEnv, make_env
from tests.stopfix import STOPPED_AUTO, prime_rule, stop_env
from tests.storefix import add_item, add_pending
from tests.test_sync import claims_of, dump

REVERT = ("--yes", "--to=To Do")
CHILD_TIMEOUT = 120


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path) -> StartEnv:
    made = make_env(monkeypatch, fakes, tmp_path)
    return made


def arm(env: StartEnv, *, status: str = "In Progress", assignee: str | None = ME) -> None:
    """A starting item whose job failed and whose agent never ran: sync restores it."""
    env.fakes.reset_rules()
    env.fakes.respond("ticket-queue", "claims", payload=claims_of(env))
    env.fakes.respond("jobsctl", "show", payload=job_object("failed"))
    live(env, status=status, assignee=assignee)
    revert_plans(env)
    no_agent(env)
    env.fakes.respond("jobsctl", "show", payload=job_object("failed"), first=True)


def child_sync(env: StartEnv) -> tuple[int, str, str]:
    proc = child_cli(env, "sync", actor="auto:cron")
    try:
        out, err = proc.communicate(timeout=CHILD_TIMEOUT)
    finally:
        if proc.poll() is None:  # exactly the process this test started
            proc.kill()
            proc.wait()
    return proc.returncode, out, err


def answered(env: StartEnv, tool: str, command: tuple[str, ...], *has: str) -> int:
    return len(
        [
            c
            for c in env.fakes.calls(tool)
            if c.command == command and c.exit is not None and all(h in c.argv for h in has)
        ]
    )


# (name, when, tool, command, argv_has, ticket after the crash)
WINDOWS = [
    ("before-claims", "before", "ticket-queue", "claims", (), ("In Progress", ME)),
    ("after-claims", "after", "ticket-queue", "claims", (), ("In Progress", ME)),
    ("after-job-show", "after", "jobsctl", "show", (), ("In Progress", ME)),
    ("after-adoption", "after", "agent-spawn", "list", (), ("In Progress", ME)),
    ("before-status-write", "before", "ticketctl", "transition", REVERT, ("In Progress", ME)),
    ("after-status-write", "after", "ticketctl", "transition", REVERT, ("To Do", ME)),
    ("after-assign-write", "after", "ticketctl", "update", ("--yes",), ("To Do", None)),
    ("before-release", "before", "ticket-queue", "release", (), ("To Do", None)),
    ("after-release", "after", "ticket-queue", "release", (), ("To Do", None)),
]


@pytest.mark.parametrize(
    ("when", "tool", "command", "has", "after"),
    [w[1:] for w in WINDOWS],
    ids=[w[0] for w in WINDOWS],
)
def test_a_later_sync_finishes_a_sync_that_was_killed_anywhere(
    env: StartEnv,
    when: str,
    tool: str,
    command: str,
    has: tuple[str, ...],
    after: tuple[str, str | None],
) -> None:
    add_job_item(env, job={"id": JOB, "status": "running", "foreground": False})
    env.store.conn.commit()
    arm(env)
    env.fakes.crash(when, tool, command, argv_has=has, first=True)
    code, out, err = child_sync(env)
    assert code == -signal.SIGKILL, (code, err[-400:])
    landed = answered(env, "ticketctl", ("transition",), *REVERT)
    env.fakes.reset_rules()
    arm(env, status=after[0], assignee=after[1])
    code, out, err = child_sync(env)
    assert code == 0, (out, err[-400:])
    row = env.row()
    assert row is not None and row["phase"] == "failed" and row["restore_state"] == "done"
    assert row["cleanup_claim"] == "released"
    assert answered(env, "ticketctl", ("transition",), *REVERT) - landed <= 1
    assert answered(env, "ticketctl", ("transition",), *REVERT) <= 1
    env.fakes.respond("ticket-queue", "claims", payload=listing(), first=True)  # it was released
    settled, calls = dump(env), len(env.fakes.calls())
    code, out, err = child_sync(env)
    assert code == 0
    now = dump(env)
    changed = {
        (t, k): (a[k], b[k])
        for t in settled
        for a, b in zip(settled[t], now[t], strict=True)
        for k in a
        if a[k] != b[k]
    }
    assert changed == {} and now == settled
    writes = [
        c
        for c in env.fakes.calls()[calls:]
        if c.command and c.command[0] in ("transition", "update", "release", "claim", "cancel")
    ]
    assert [c.argv for c in writes] == []
    assert env.store.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0


# the listing time of the claims: taken when a test starts (the children read the real clock, so
# an import-time value goes stale in a long run) and fixed within the test, so a repeated run
# reads the same facts
_CLAIM_CLOCK: list[datetime] = []


@pytest.fixture(autouse=True)
def claim_clock() -> Iterator[None]:
    _CLAIM_CLOCK[:] = [datetime.now(UTC).replace(microsecond=0)]
    yield
    _CLAIM_CLOCK.clear()


def claim_now() -> datetime:
    return _CLAIM_CLOCK[0]


def fresh_claims(env: StartEnv) -> dict[str, Any]:
    """The claim as a child process (the real clock) sees it: held and far from lapsing."""
    return listing(entry(KEY, holder=env.holder, now=claim_now()))


def test_two_syncs_at_once_one_does_the_work_and_the_other_asks_for_a_rerun(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = make_env(monkeypatch, fakes, tmp_path, extra="sync:\n  call_timeout: 5s\n")
    add_job_item(env, job={"id": JOB, "status": "running", "foreground": False})
    env.store.conn.commit()
    env.fakes.respond("ticket-queue", "claims", payload=fresh_claims(env))
    env.fakes.respond("agent-spawn", "list", payload={"agents": []})
    env.fakes.hang("jobsctl", "show")  # the run that holds the lease stays in it for 5 seconds
    first = child_cli(env, "sync", actor="auto:cron")
    second = child_cli(env, "sync", actor="auto:cron")
    outputs: list[dict[str, Any]] = []
    try:
        for proc in (first, second):
            out, err = proc.communicate(timeout=CHILD_TIMEOUT)
            assert proc.returncode in (0, 12), err[-400:]
            outputs.append(json.loads(out))
    finally:
        for proc in (first, second):
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        env.fakes.stop_leftovers()
    worked = [o for o in outputs if not o["already_running"]]
    waited = [o for o in outputs if o["already_running"]]
    assert len(worked) == 1 and len(waited) == 1 and waited[0]["items"] == []
    assert worked[0]["rerun"] is True  # the second sync asked for another pass
    row = env.row()
    assert row is not None and row["phase"] == "starting"
    assert env.store.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0


def test_stop_racing_sync_leaves_a_consistent_store(
    monkeypatch: pytest.MonkeyPatch, fakes: FakeTools, tmp_path: Path
) -> None:
    env = stop_env(monkeypatch, fakes, tmp_path, rule=STOPPED_AUTO)
    env.fakes.respond("ticket-queue", "claims", payload=fresh_claims(env))
    prime_rule(env)
    stopper = child_cli(env, "stop", KEY, actor="human:t")
    syncer = child_cli(env, "sync", actor="auto:cron")
    try:
        stopped, serr = stopper.communicate(timeout=CHILD_TIMEOUT)
        assert stopper.returncode == 0, (stopped[-400:], serr[-400:])
        out, err = syncer.communicate(timeout=CHILD_TIMEOUT)
        assert syncer.returncode == 0, (out, err[-400:])
    finally:
        for proc in (stopper, syncer):
            if proc.poll() is None:
                proc.kill()
                proc.wait()
    row = env.row()
    assert row is not None and row["phase"] == "stopped" and row["cleanup_claim"] == "released"
    releases = [c for c in env.fakes.calls("ticket-queue") if c.command == ("release",)]
    assert len(releases) == 1
    assert env.store.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0


# --- crash windows of the other steps ------------------------------------------------------------


def child_ok(env: StartEnv) -> None:
    code, out, err = child_sync(env)
    assert code == 0, (out[-400:], err[-400:])


def converges(
    env: StartEnv,
    crash: tuple[str, str, str, tuple[str, ...]],
    prime: Callable[[StartEnv, bool], None],
    check: Callable[[StartEnv], None],
) -> None:
    """Kill a ``sync`` child at ``crash`` (when, tool, command, argv_has), run it again over what
    it left and check the end state, then a third run that must change nothing and write nothing."""
    when, tool, command, has = crash
    prime(env, False)
    env.fakes.crash(when, tool, command, argv_has=has, first=True)
    code, _, err = child_sync(env)
    assert code == -signal.SIGKILL, (code, err[-400:])
    env.fakes.reset_rules()
    prime(env, True)
    child_ok(env)
    check(env)
    env.fakes.reset_rules()
    prime(env, True)
    settled, calls = dump(env), len(env.fakes.calls())
    child_ok(env)
    now = dump(env)
    changed = {
        (t, k): (a[k], b[k])
        for t in settled
        for a, b in zip(settled[t], now[t], strict=True)
        for k in a
        if a[k] != b[k]
    }
    assert changed == {} and now == settled
    writes = [
        c
        for c in env.fakes.calls()[calls:]
        if c.command and c.command[0] in ("transition", "update", "release", "claim", "cancel")
    ]
    assert [c.argv for c in writes] == []
    assert env.store.conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 0


def attention_names(env: StartEnv, work_id: str = "") -> set[str]:
    row = env.row(work_id or "main:" + KEY)
    assert row is not None
    return {e["reason"] for e in json.loads(row["attention"])}


# Expiry: the expired start record, its claim release and the failed item
OTHER = "main:PEND-1"


def setup_expiry(env: StartEnv) -> None:
    add_item(env.store, OTHER, phase="pending", cleanup_claim="held", repo="host.example/org/repo")
    add_pending(env.store, OTHER, "pd-aaaaaaaa", action="start", expires="2026-12-01T00:00:00Z")
    env.store.conn.commit()


def prime_expiry(env: StartEnv, _after: bool) -> None:
    env.fakes.respond("ticket-queue", "claims", payload=listing())


def check_expiry(env: StartEnv) -> None:
    row = env.row(OTHER)
    assert row is not None and row["phase"] == "failed" and row["cleanup_claim"] == "released"
    status = env.store.conn.execute("SELECT status FROM pending").fetchone()[0]
    assert status == "expired" and "pending_expired" in attention_names(env, OTHER)


@pytest.mark.parametrize("when", ["before", "after"])
def test_a_sync_killed_around_the_release_of_an_expiry_is_finished_by_the_next(
    env: StartEnv, when: str
) -> None:
    setup_expiry(env)
    converges(env, (when, "ticket-queue", "release", ()), prime_expiry, check_expiry)


# Repair: the restore of an applying item
def prime_applying(env: StartEnv, after_status: tuple[str, str | None]) -> None:
    env.fakes.respond("ticket-queue", "claims", payload=listing())
    live(env, status=after_status[0], assignee=after_status[1])
    revert_plans(env)
    no_agent(env)


REPAIR_WINDOWS = [
    ("after-adoption", "after", "agent-spawn", "list", (), ("In Progress", ME)),
    ("after-get", "after", "ticketctl", "get", (FIELDS,), ("In Progress", ME)),
    ("after-status-write", "after", "ticketctl", "transition", REVERT, ("To Do", ME)),
    ("after-assign-write", "after", "ticketctl", "update", ("--yes",), ("To Do", None)),
    ("before-release", "before", "ticket-queue", "release", (), ("To Do", None)),
]


@pytest.mark.parametrize(
    ("when", "tool", "command", "has", "after"),
    [w[1:] for w in REPAIR_WINDOWS],
    ids=[w[0] for w in REPAIR_WINDOWS],
)
def test_a_sync_killed_in_the_restore_of_an_applying_item_is_finished_by_the_next(
    env: StartEnv,
    when: str,
    tool: str,
    command: str,
    has: tuple[str, ...],
    after: tuple[str, str | None],
) -> None:
    seed_applying(env)

    def prime(e: StartEnv, second: bool) -> None:
        prime_applying(e, after if second else ("In Progress", ME))

    def check(e: StartEnv) -> None:
        row = e.row()
        assert row is not None and row["phase"] == "failed" and row["restore_state"] == "done"
        assert row["cleanup_claim"] == "released"
        assert answered(e, "ticketctl", ("transition",), *REVERT) <= 1

    converges(env, (when, tool, command, has), prime, check)


# Agents and Jobs: the stored agent facts, the move to working and the job status
def setup_live_agent(env: StartEnv) -> None:
    add_job_item(env, job={"id": JOB, "status": "queued", "foreground": False})
    stored_agent_row(env)


def stored_agent_row(env: StartEnv) -> None:
    env.store.conn.execute("UPDATE work_items SET agent = ?", (json.dumps(stored_agent()),))
    env.store.conn.commit()


def prime_live_agent(env: StartEnv, _after: bool) -> None:
    env.fakes.respond("ticket-queue", "claims", payload=fresh_claims(env))
    env.fakes.respond("jobsctl", "show", payload=job_object("running"))
    env.fakes.respond(
        "agent-spawn", "show",
        payload=show_doc(status="live", attention=None, park_reason=None,
                         csession_id="cs-abcdefgh", runs=[run_entry(None)]),
    )  # fmt: skip


def check_live_agent(env: StartEnv) -> None:
    row = env.row()
    assert row is not None and row["phase"] == "working"
    assert json.loads(row["agent"])["status"] == "live"
    assert json.loads(row["job"])["status"] == "running"


@pytest.mark.parametrize(
    ("when", "tool"),
    [("after", "agent-spawn"), ("before", "jobsctl"), ("after", "jobsctl")],
    ids=["after-agent-show", "before-job-show", "after-job-show"],
)
def test_a_sync_killed_around_the_agent_and_job_reads_is_finished_by_the_next(
    env: StartEnv, when: str, tool: str
) -> None:
    setup_live_agent(env)
    converges(env, (when, tool, "show", ()), prime_live_agent, check_live_agent)


# Claims: renew and re-take
def setup_claim_item(env: StartEnv) -> None:
    add_job_item(env, job={"id": JOB, "status": "running", "foreground": False})
    env.store.conn.commit()


def prime_claim(mode: str) -> Callable[[StartEnv, bool], None]:
    def prime(env: StartEnv, after: bool) -> None:
        env.fakes.respond("jobsctl", "show", payload=job_object("running"))
        no_agent(env)
        if mode == "renew" and not after:
            lapsing = entry(KEY, holder=env.holder, remaining=100, now=claim_now())
            env.fakes.respond("ticket-queue", "claims", payload=listing(lapsing))
        elif mode == "retake" and not after:
            env.fakes.respond("ticket-queue", "claims", payload=listing())
        else:
            env.fakes.respond("ticket-queue", "claims", payload=fresh_claims(env))
        env.fakes.respond(
            "ticket-queue", "claim",
            payload=claim_answer(KEY, holder=env.holder, renewed=mode == "renew"),
        )  # fmt: skip

    return prime


def check_claim(env: StartEnv) -> None:
    row = env.row()
    assert row is not None and row["phase"] == "starting" and row["cleanup_claim"] == "held"
    assert "claim_lost" not in attention_names(env)


@pytest.mark.parametrize("mode", ["renew", "retake"])
@pytest.mark.parametrize("when", ["before", "after"])
def test_a_sync_killed_around_a_claim_renewal_or_retake_is_finished_by_the_next(
    env: StartEnv, mode: str, when: str
) -> None:
    setup_claim_item(env)
    has = ("--renew",) if mode == "renew" else ()
    converges(env, (when, "ticket-queue", "claim", has), prime_claim(mode), check_claim)


# Attention and the outbox: the mark of a failed step and its post-attention delivery
KILL_HOOK = 'hooks:\n  {hook}:\n    - {{cmd: "kill -9 $PPID", timeout: 30}}\n'


def prime_failing_job(env: StartEnv, _after: bool) -> None:
    env.fakes.respond("ticket-queue", "claims", payload=fresh_claims(env))
    env.fakes.respond("agent-spawn", "list", payload={"agents": []})
    env.fakes.fail_error("jobsctl", 12, "version_skew", "boom", "show")


def prime_healthy_job(env: StartEnv, _after: bool) -> None:
    env.fakes.respond("ticket-queue", "claims", payload=fresh_claims(env))
    env.fakes.respond("agent-spawn", "list", payload={"agents": []})
    env.fakes.respond("jobsctl", "show", payload=job_object("running"))


def test_a_sync_killed_right_after_a_failed_read_leaves_no_mark_and_the_next_is_clean(
    env: StartEnv,
) -> None:
    add_job_item(env, job={"id": JOB, "status": "running", "foreground": False})
    env.store.conn.commit()
    prime_failing_job(env, False)
    env.fakes.crash("after", "jobsctl", "show", first=True)
    code, _, err = child_sync(env)
    assert code == -signal.SIGKILL, err[-400:]
    assert attention_names(env) == set()  # the mark is written after the steps
    env.fakes.reset_rules()
    prime_healthy_job(env, True)
    child_ok(env)
    assert attention_names(env) == set()


def test_a_sync_killed_while_delivering_the_mark_leaves_the_event_for_the_next(
    env: StartEnv,
) -> None:
    add_job_item(env, job={"id": JOB, "status": "running", "foreground": False})
    env.store.conn.commit()
    cfg = Path(env.cfg)
    original = cfg.read_text(encoding="utf-8")
    cfg.write_text(original + KILL_HOOK.format(hook="post-attention"), encoding="utf-8")
    prime_failing_job(env, False)
    code, _, err = child_sync(env)
    assert code == -signal.SIGKILL, err[-400:]
    assert attention_names(env) == {"sync_failed"}  # committed before the delivery
    rows = env.store.conn.execute("SELECT hook, status FROM outbox").fetchall()
    assert rows == [("post-attention", "pending")]
    cfg.write_text(original, encoding="utf-8")
    env.fakes.reset_rules()
    prime_healthy_job(env, True)
    child_ok(env)
    assert attention_names(env) == set()  # the next sync handled the item
    assert env.store.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0


def test_a_sync_killed_while_delivering_the_restore_event_leaves_it_for_the_next(
    env: StartEnv,
) -> None:
    add_job_item(env, job={"id": JOB, "status": "running", "foreground": False})
    env.store.conn.commit()
    arm(env)
    cfg = Path(env.cfg)
    original = cfg.read_text(encoding="utf-8")
    cfg.write_text(original + KILL_HOOK.format(hook="post-start-failed"), encoding="utf-8")
    code, _, err = child_sync(env)
    assert code == -signal.SIGKILL, err[-400:]
    row = env.row()
    assert row is not None and row["phase"] == "failed" and row["restore_state"] == "done"
    rows = env.store.conn.execute("SELECT hook, status FROM outbox").fetchall()
    assert rows == [("post-start-failed", "pending")]
    cfg.write_text(original, encoding="utf-8")
    env.fakes.reset_rules()
    env.fakes.respond("ticket-queue", "claims", payload=listing())
    child_ok(env)
    assert env.store.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0
    assert answered(env, "ticketctl", ("transition",), *REVERT) == 1
