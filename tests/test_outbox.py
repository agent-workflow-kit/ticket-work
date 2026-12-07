"""The outbox: at-least-once delivery with a stable ``event_id``, bounded retries and growth."""

from __future__ import annotations

import json
import re
import signal
import subprocess
import sys
import textwrap
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.helpers import isolated_env, validate_against
from tests.hookfix import payload, sh
from ticket_work import outbox
from ticket_work.gateway import Gateway
from ticket_work.hooks import HookError, Hooks, PostResult
from ticket_work.outbox import MAX_ATTEMPTS, counts, deliver, enqueue
from ticket_work.statedir import StateError
from ticket_work.store import Store

BASE_ENV = {"PATH": "/nonexistent-dir", "HOME": "/nonexistent-home"}


class Crash(BaseException):
    """A process crash in the middle of a delivery (nothing after it runs)."""


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    with Store.open("h", state_dir=tmp_path / "state") as opened:
        yield opened


def hooks_for(
    tmp_path: Path, name: str, *commands: str, state: bool = False, cls: type[Hooks] = Hooks
) -> Hooks:
    config = {"hooks": {name: [{"cmd": c, "timeout": 5} for c in commands]}}
    return cls(
        Gateway(stop_grace=0.3),
        config,
        env_source=BASE_ENV,
        state_dir=tmp_path / "state" if state else None,
    )


def recorder_cmd(path: Path) -> str:
    """A hook that appends the ``event_id`` it was given to ``path``."""
    return sh(
        "import json, sys\n"
        f"open({str(path)!r}, 'a').write(json.load(sys.stdin)['event_id'] + '\\n')"
    )


def add(store: Store, hook: str = "post-link", **override: Any) -> str:
    with store.transaction() as conn:
        return enqueue(conn, hook, payload(hook, **override))


def rows(store: Store) -> list[tuple[str, str, int]]:
    return [
        (r[0], r[1], r[2])
        for r in store.conn.execute("SELECT event_id, status, attempts FROM outbox ORDER BY seq")
    ]


# --- enqueue ----------------------------------------------------------------------------------


def test_an_event_has_a_valid_unique_id_and_a_valid_stored_payload(store: Store) -> None:
    first, second = add(store), add(store)
    assert first != second
    for event_id in (first, second):
        assert re.fullmatch(r"ev-[a-z2-7]{26}", event_id)
    stored = json.loads(
        store.conn.execute("SELECT payload FROM outbox WHERE event_id = ?", (first,)).fetchone()[0]
    )
    assert stored["event_id"] == first
    validate_against("hooks/post-link.json", stored)


def test_an_event_is_written_only_inside_a_transaction(store: Store) -> None:
    with pytest.raises(HookError):
        enqueue(store.conn, "post-link", payload("post-link"))
    assert rows(store) == []


def test_a_rolled_back_state_change_leaves_no_event(store: Store) -> None:
    with pytest.raises(RuntimeError):
        with store.transaction() as conn:
            enqueue(conn, "post-link", payload("post-link"))
            raise RuntimeError("the state change failed")
    assert rows(store) == []


@pytest.mark.parametrize("hook", ["pre-enqueue", "post-nothing"])
def test_only_post_hooks_are_enqueued(store: Store, hook: str) -> None:
    with pytest.raises(HookError):
        with store.transaction() as conn:
            enqueue(conn, hook, {})


def test_an_invalid_payload_is_not_enqueued(store: Store) -> None:
    with pytest.raises(HookError):
        add(store, change="rewrite")
    assert rows(store) == []


# --- delivery ---------------------------------------------------------------------------------


def test_a_delivered_event_is_deleted_and_carries_its_event_id(
    store: Store, tmp_path: Path
) -> None:
    seen = tmp_path / "seen"
    event_id = add(store)
    report = deliver(store, hooks_for(tmp_path, "post-link", recorder_cmd(seen)))
    assert (report.delivered, report.failed, report.dead) == (1, 0, 0)
    assert seen.read_text() == event_id + "\n"
    assert rows(store) == []


def test_events_are_delivered_oldest_first(store: Store, tmp_path: Path) -> None:
    seen = tmp_path / "seen"
    ids = [add(store) for _ in range(4)]
    deliver(store, hooks_for(tmp_path, "post-link", recorder_cmd(seen)))
    assert seen.read_text().split() == ids


def test_an_event_of_a_hook_with_no_command_is_dropped_unrun(store: Store, tmp_path: Path) -> None:
    add(store, "post-attention")
    report = deliver(store, hooks_for(tmp_path, "post-link", "false"))
    assert report.delivered == 1
    assert rows(store) == []


def test_a_crash_during_delivery_redelivers_the_same_event_id(store: Store, tmp_path: Path) -> None:
    seen = tmp_path / "seen"

    class CrashAfterRun(Hooks):
        def run_post(self, name: str, payload: Any, *, final: bool = False) -> PostResult:
            super().run_post(name, payload, final=final)
            raise Crash

    event_id = add(store)
    with pytest.raises(Crash):
        deliver(store, hooks_for(tmp_path, "post-link", recorder_cmd(seen), cls=CrashAfterRun))
    assert rows(store) == [(event_id, "pending", 1)]  # the attempt was counted before the run
    store.close()
    with Store.open("h", state_dir=tmp_path / "state") as reopened:
        report = deliver(reopened, hooks_for(tmp_path, "post-link", recorder_cmd(seen)))
        assert report.delivered == 1
        assert rows(reopened) == []
    assert seen.read_text().split() == [event_id, event_id]


def test_a_real_process_crash_leaves_the_event_for_the_next_delivery(
    store: Store, tmp_path: Path
) -> None:
    """The delivering process is killed by its own hook (SIGKILL), mid-delivery."""
    seen = tmp_path / "seen"
    event_id = add(store)
    store.close()
    script = tmp_path / "deliver.py"
    script.write_text(
        textwrap.dedent(
            f"""
            import sys
            from pathlib import Path
            from ticket_work.gateway import Gateway
            from ticket_work.hooks import Hooks
            from ticket_work.outbox import deliver
            from ticket_work.store import Store
            kill = "import os, signal; os.kill(os.getppid(), signal.SIGKILL)"
            cmd = "exec {sys.executable} -c '" + kill + "'"
            config = {{"hooks": {{"post-link": [{{"cmd": cmd, "timeout": 20}}]}}}}
            with Store.open("h", state_dir=Path({str(tmp_path / "state")!r})) as s:
                deliver(s, Hooks(Gateway(), config, env_source={{"PATH": "/nonexistent-dir"}}))
            """
        )
    )
    child = subprocess.run(
        [sys.executable, "-I", str(script)],
        env={**isolated_env(tmp_path), "PATH": "/nonexistent-dir"},
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert child.returncode == -signal.SIGKILL
    with Store.open("h", state_dir=tmp_path / "state") as reopened:
        assert rows(reopened) == [(event_id, "pending", 1)]
        report = deliver(reopened, hooks_for(tmp_path, "post-link", recorder_cmd(seen)))
        assert report.delivered == 1
    assert seen.read_text() == event_id + "\n"


def test_a_failing_event_is_retried_with_the_same_id_then_dead(
    store: Store, tmp_path: Path
) -> None:
    seen = tmp_path / "seen"
    command = sh(
        "import json, sys\n"
        f"open({str(seen)!r}, 'a').write(json.load(sys.stdin)['event_id'] + '\\n')\n"
        "sys.exit(1)"
    )
    hooks = hooks_for(tmp_path, "post-link", command, state=True)
    event_id = add(store)
    for attempt in range(1, MAX_ATTEMPTS):
        report = deliver(store, hooks)
        assert (report.failed, report.dead) == (1, 0)
        assert rows(store) == [(event_id, "pending", attempt)]
    report = deliver(store, hooks)
    assert (report.failed, report.dead) == (0, 1)
    assert rows(store) == [(event_id, "dead", MAX_ATTEMPTS)]
    assert deliver(store, hooks).delivered == 0  # a dead event is never run again
    assert seen.read_text().split() == [event_id] * MAX_ATTEMPTS
    log = [json.loads(x) for x in (tmp_path / "state" / "log.jsonl").read_text().splitlines()]
    assert [r["level"] for r in log] == ["warn"] * (MAX_ATTEMPTS - 1) + ["error"]
    assert {r["event_id"] for r in log} == {event_id}


def test_a_hook_that_kills_the_tool_every_run_ends_dead_and_the_next_row_goes_out(
    store: Store, tmp_path: Path
) -> None:
    runs = tmp_path / "runs"
    seen = tmp_path / "seen"

    class Poison(Hooks):
        def run_post(self, name: str, payload: Any, *, final: bool = False) -> PostResult:
            if payload["pr_ids"] == ["bad"]:
                with runs.open("a") as handle:
                    handle.write("run\n")
                raise Crash
            return super().run_post(name, payload, final=final)

    bad = add(store, pr_ids=["bad"])
    good = add(store)
    crashing = hooks_for(tmp_path, "post-link", recorder_cmd(seen), cls=Poison)
    for _ in range(MAX_ATTEMPTS):
        with pytest.raises(Crash):
            deliver(store, crashing)
    assert rows(store)[0] == (bad, "pending", MAX_ATTEMPTS)
    report = deliver(store, crashing)
    assert (report.dead, report.delivered) == (1, 1)
    assert rows(store) == [(bad, "dead", MAX_ATTEMPTS)]
    assert runs.read_text().count("run") == MAX_ATTEMPTS  # never a 7th run
    assert seen.read_text() == good + "\n"


def test_a_row_left_pending_at_the_attempt_limit_is_never_run_again(
    store: Store, tmp_path: Path
) -> None:
    seen = tmp_path / "seen"
    event_id = add(store)
    with store.transaction() as conn:
        conn.execute("UPDATE outbox SET attempts = ?", (MAX_ATTEMPTS,))
    hooks = hooks_for(tmp_path, "post-link", recorder_cmd(seen), state=True)
    report = deliver(store, hooks)
    assert (report.delivered, report.failed, report.dead, report.deferred) == (0, 0, 1, 0)
    assert rows(store) == [(event_id, "dead", MAX_ATTEMPTS)]
    assert not seen.exists()
    log = [json.loads(x) for x in (tmp_path / "state" / "log.jsonl").read_text().splitlines()]
    assert [(r["level"], r["event_id"], r["hook"]) for r in log] == [
        ("error", event_id, "post-link")
    ]
    validate_against("log.json", log[0])


def test_a_failing_event_does_not_hold_back_the_later_ones(store: Store, tmp_path: Path) -> None:
    seen = tmp_path / "seen"
    command = sh(
        "import json, sys\n"
        "p = json.load(sys.stdin)\n"
        f"open({str(seen)!r}, 'a').write(p['event_id'] + '\\n')\n"
        "sys.exit(1 if p['pr_ids'] == ['bad'] else 0)"
    )
    bad = add(store, pr_ids=["bad"])
    good = add(store)
    report = deliver(store, hooks_for(tmp_path, "post-link", command))
    assert (report.delivered, report.failed) == (1, 1)
    assert seen.read_text().split() == [bad, good]
    assert rows(store) == [(bad, "pending", 1)]


def test_a_hook_that_floods_output_fails_the_delivery(store: Store, tmp_path: Path) -> None:
    flood = sh(
        "import sys\nwhile True:\n    sys.stdout.write('x' * 65536)\n    sys.stdout.flush()\n"
    )
    add(store)
    report = deliver(store, hooks_for(tmp_path, "post-link", flood))
    assert report.failed == 1


def test_a_stored_payload_that_no_longer_validates_is_never_sent(
    store: Store, tmp_path: Path
) -> None:
    seen = tmp_path / "seen"
    event_id = add(store)
    with store.transaction() as conn:
        conn.execute(
            "UPDATE outbox SET payload = ? WHERE event_id = ?", ('{"tool": "x"}', event_id)
        )
        conn.execute(
            "INSERT INTO outbox(event_id, hook, payload, created) "
            "VALUES ('ev-notobj01', 'post-link', '[1]', 'now')"
        )
    hooks = hooks_for(tmp_path, "post-link", recorder_cmd(seen))
    for _ in range(MAX_ATTEMPTS):
        deliver(store, hooks)
    assert not seen.exists()
    assert {status for _, status, _ in rows(store)} == {"dead"}


def test_the_delivery_writes_go_through_the_callers_leases(store: Store, tmp_path: Path) -> None:
    class Lease:
        def __init__(self) -> None:
            self.verified = 0

        def verify(self, conn: Any) -> None:
            self.verified += 1

    lease = Lease()
    add(store)
    deliver(store, hooks_for(tmp_path, "post-link", "true"), lease)
    assert lease.verified == 2  # the write-ahead count and the outcome

    class Lost:
        def verify(self, conn: Any) -> None:
            raise StateError("lease_lost", "gone")

    add(store)
    with pytest.raises(StateError):
        deliver(store, hooks_for(tmp_path, "post-link", "true"), Lost())
    assert counts(store.conn) == {"pending": 1}


# --- bounds -----------------------------------------------------------------------------------


def test_pending_events_are_bounded_oldest_dead_first(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(outbox, "MAX_PENDING", 5)
    monkeypatch.setattr(outbox, "MAX_DEAD", 100)
    ids = [add(store) for _ in range(8)]
    assert counts(store.conn) == {"pending": 5, "dead": 3}
    assert [(e, s) for e, s, _ in rows(store)] == [(e, "dead") for e in ids[:3]] + [
        (e, "pending") for e in ids[3:]
    ]


def test_an_event_pushed_out_by_the_pending_bound_is_logged_as_an_error(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(outbox, "MAX_PENDING", 2)
    state = tmp_path / "state"
    ids: list[str] = []
    for _ in range(4):
        with store.transaction() as conn:
            ids.append(enqueue(conn, "post-link", payload("post-link"), state_dir=state))
    assert [e for e, s, _ in rows(store) if s == "dead"] == ids[:2]
    log = [json.loads(x) for x in (state / "log.jsonl").read_text().splitlines()]
    assert [(r["level"], r["event_id"], r["hook"]) for r in log] == [
        ("error", ids[0], "post-link"),
        ("error", ids[1], "post-link"),
    ]
    for record in log:
        validate_against("log.json", record)


def test_dead_events_are_bounded_oldest_deleted_first(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(outbox, "MAX_PENDING", 2)
    monkeypatch.setattr(outbox, "MAX_DEAD", 3)
    ids = [add(store) for _ in range(12)]
    assert counts(store.conn) == {"pending": 2, "dead": 3}
    assert [e for e, _, _ in rows(store)] == ids[-5:]


def test_one_delivery_handles_at_most_the_batch(store: Store, tmp_path: Path) -> None:
    for _ in range(5):
        add(store)
    report = deliver(store, hooks_for(tmp_path, "post-link", "true"), limit=3)
    assert (report.delivered, report.deferred) == (3, 2)
    assert counts(store.conn) == {"pending": 2}


def test_a_delivery_stops_starting_events_when_its_budget_is_spent(
    store: Store, tmp_path: Path
) -> None:
    for _ in range(4):
        add(store)
    ticks = iter(range(0, 1000, 10))
    report = deliver(
        store,
        hooks_for(tmp_path, "post-link", "true"),
        budget_s=15,
        clock=lambda: float(next(ticks)),
    )
    assert (report.delivered, report.deferred) == (1, 3)
    assert counts(store.conn) == {"pending": 3}
