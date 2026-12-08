"""Fixtures of the claims tests: ticket-queue answers built from the pinned samples, a store with
work items and one mutable clock (``durations.now`` is the clock of the code under test)."""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.fakes import Call, FakeTools
from tests.helpers import isolated_env
from tests.storefix import add_item
from ticket_work import durations
from ticket_work.claims import Claims
from ticket_work.gateway import Gateway
from ticket_work.leases import Leases
from ticket_work.statedir import state_dir_path
from ticket_work.store import Store

INSTANCE = "t"
NOW = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
SAMPLES = Path(__file__).parent / "fakebin" / "samples" / "ticket-queue"
SITE = "main"


def sample(rel: str) -> Any:
    return json.loads((SAMPLES / f"{rel}.json").read_text(encoding="utf-8"))


def ts(moment: datetime) -> str:
    return durations.format_ts(moment)


def entry(
    key: str = "AB-1",
    *,
    holder: str,
    site: str = SITE,
    renewed_ago: int = 600,
    remaining: int = 10_000,
    ttl: int = 14_400,
    state: str = "ok",
    requested: tuple[str, ...] = (),
    claimed_ago: int | None = None,
    now: datetime = NOW,
) -> dict[str, Any]:
    """A live claim as ``claims --holder`` lists it (``claimed_ago`` defaults to one minute before
    the last renewal; a negative value puts ``claimed_at`` after ``now``)."""
    claimed = renewed_ago + 60 if claimed_ago is None else claimed_ago
    base = copy.deepcopy(sample("claims/default")["claims"][0])
    base.update(
        {
            "key": key,
            "site": site,
            "requested_keys": list(requested),
            "ref": f"{site}:{key}",
            "holder": holder,
            "claimed_at": ts(now - timedelta(seconds=claimed)),
            "renewed_at": ts(now - timedelta(seconds=renewed_ago)),
            "expires_at": ts(now + timedelta(seconds=remaining)),
            "expires_in_s": remaining,
            "ttl_s": ttl,
            "ticket_state": state,
        }
    )
    return base


def hidden(key: str = "AB-9", site: str = SITE) -> dict[str, Any]:
    return {"site": site, "key": key, "requested_keys": [], "hidden": True}


def listing(*claims: dict[str, Any], complete: bool = True) -> dict[str, Any]:
    base = copy.deepcopy(sample("claims/default"))
    base["claims"] = list(claims)
    base["count"] = len(claims)
    base["complete"] = complete
    return base


def claim_answer(
    key: str = "AB-1",
    *,
    holder: str,
    site: str = SITE,
    renewed: bool = False,
    remaining: int = 14_400,
    state: str = "ok",
    now: datetime = NOW,
) -> dict[str, Any]:
    """The ``claim --json`` document."""
    base = copy.deepcopy(sample("claim/default"))
    base["renewed"] = renewed
    base["ticket"].update({"key": key, "site": site, "ref": f"{site}:{key}"})
    base["claim"].update(
        {
            "key": key,
            "site": site,
            "ref": f"{site}:{key}",
            "holder": holder,
            "claimed_at": ts(now),
            "renewed_at": ts(now),
            "expires_at": ts(now + timedelta(seconds=remaining)),
            "expires_in_s": remaining,
            "ttl_s": 14_400,
            "ticket_state": state,
        }
    )
    return base


def next_answer(key: str = "AB-1", *, holder: str, site: str = SITE) -> dict[str, Any]:
    base = copy.deepcopy(sample("next/claim"))
    claimed = claim_answer(key, holder=holder, site=site)
    base["ticket"].update({"key": key, "site": site, "ref": f"{site}:{key}"})
    base["claim"] = claimed["claim"]
    return base


# Fake rules with ``nth`` count, per rule, the calls that match its tool, command and ``argv_has``
# filters: ``nth=1`` is the first such call of the test (not of one step), so a test that runs
# several steps must count across all of them. A rule whose ``nth`` never comes up is silent.


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def advance(self, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)


@dataclass
class Env:
    store: Store
    leases: Leases
    claims: Claims
    fakes: FakeTools
    clock: Clock
    holder: str
    state_dir: Path

    def item(self, key: str = "AB-1", **fields: Any) -> str:
        fields.setdefault("updated", ts(self.clock.now))
        return add_item(self.store, f"{SITE}:{key}", **fields)

    def calls(self, *command: str) -> list[Call]:
        return [c for c in self.fakes.calls("ticket-queue") if c.command == command]

    def writes(self) -> list[Call]:
        return [c for c in self.fakes.calls("ticket-queue") if c.command[0] != "claims"]

    def row(self, work_id: str) -> dict[str, Any]:
        cur = self.store.conn.execute("SELECT * FROM work_items WHERE id = ?", (work_id,))
        names = [d[0] for d in cur.description]
        return dict(zip(names, cur.fetchone(), strict=True))

    def attention(self, work_id: str) -> list[str]:
        return [e["reason"] for e in json.loads(self.row(work_id)["attention"])]

    def audit(self) -> list[dict[str, Any]]:
        path = self.state_dir / "audit.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def make_env(
    monkeypatch: pytest.MonkeyPatch,
    fakes: FakeTools,
    tmp_path: Path,
    *,
    ttl: str | None = None,
    renew_below: float = 0.5,
    orphan_after: timedelta = timedelta(minutes=15),
) -> Env:
    monkeypatch.setenv("TICKET_WORK_INSTANCE", INSTANCE)
    clock = Clock()
    monkeypatch.setattr(durations, "now", lambda: clock.now)
    store = Store.open(INSTANCE)
    gateway = Gateway(env={**isolated_env(tmp_path), "PATH": str(fakes.bin)})
    claims = Claims(
        gateway,
        state_dir_path(),
        store.holder,
        actor="auto:test",
        ttl=ttl,
        renew_below=renew_below,
        orphan_after=orphan_after,
    )
    return Env(store, Leases(store), claims, fakes, clock, store.holder, state_dir_path())
