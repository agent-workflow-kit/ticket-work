"""``browse`` reads the rows through the read path of ``list`` and writes nothing."""

from __future__ import annotations

import json

import pytest

from tests.storefix import add_finished, add_item, open_store, run, setup_environment, state_path
from tests.test_readside import ids, seed_mixed
from ticket_work import query
from ticket_work.browse import source
from ticket_work.store import Store


class Context:
    def open_store_if_exists(self) -> Store | None:
        return open_store() if state_path().exists() else None


@pytest.fixture(autouse=True)
def environment(monkeypatch: pytest.MonkeyPatch) -> None:
    setup_environment(monkeypatch)


def test_no_store_gives_no_rows_and_creates_nothing() -> None:
    assert source.read_rows(Context(), None) == []
    assert not state_path().exists()


def test_rows_equal_the_list_command(capsys: pytest.CaptureFixture[str]) -> None:
    seed_mixed()
    for text, all_items in [(None, False), ("phase = 'working'", False), (None, True)]:
        parsed = None if text is None else query.parse(text)
        rows = source.read_rows(Context(), parsed, all_items=all_items)
        argv = ["list"] + (["--query", text] if text else []) + (["--all"] if all_items else [])
        code, out, _ = run(capsys, *argv)
        assert code == 0
        assert [r["id"] for r in rows] == ids(out)
        assert json.loads(json.dumps(rows))  # plain data


def test_the_retention_rule_hides_old_finished_items_until_all() -> None:
    with open_store() as store:
        add_item(store, "s:K-1")
        add_finished(store, "s:K-2", updated="2020-01-01T00:00:00Z")
    shown = [r["id"] for r in source.read_rows(Context(), None)]
    everything = [r["id"] for r in source.read_rows(Context(), None, all_items=True)]
    assert "s:K-2" not in shown and "s:K-2" in everything


def test_a_query_that_costs_too_much_raises() -> None:
    with open_store() as store:
        add_item(store, "s:K-1", title="a" * 1000)
    heavy = query.parse(" OR ".join(["title LIKE '%aaaaaaaab'"] * 37))
    with pytest.raises(query.QueryError) as caught:
        source.read_rows(Context(), heavy)
    assert caught.value.reason == "too_expensive"
