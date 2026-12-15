"""Where ``browse`` gets its data: the read path of ``list`` and ``show``
(docs/design/browse-tui.md, Read path), store only, nothing created, no lease, nothing written.
No Textual import.

Every function here opens the store, reads in one connection and closes it, so nothing is held
between reads. They are called from a worker thread; each opens its own connection. Opening runs
``BEGIN IMMEDIATE`` as for ``list``, so a read can wait behind a writer up to the busy timeout.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from .. import query, readside
from ..store import Store


class HasStore(Protocol):
    def open_store_if_exists(self) -> Store | None: ...


@dataclass(frozen=True)
class Focus:
    """The answer to ``--focus``: ``found`` (``work_id`` is the item, listed or not), ``none`` or
    ``ambiguous`` (``candidates`` are the work ids that match)."""

    kind: str
    work_id: str | None = None
    candidates: tuple[str, ...] = ()


@dataclass(frozen=True)
class Snapshot:
    """One read of the list. ``total``, ``hidden_by_age`` and ``hidden_by_query`` are only filled
    when ``rows`` is empty (they tell an empty store from an empty result); otherwise they are 0."""

    rows: list[dict[str, Any]]
    total: int = 0
    hidden_by_age: int = 0
    hidden_by_query: int = 0
    focus: Focus | None = None


def read_rows(
    context: HasStore, parsed: query.Query | None, *, all_items: bool = False
) -> list[dict[str, Any]]:
    """The work summaries ``list`` shows for the query, in the query's order; none when there is no
    store yet. Raises ``query.QueryError`` (``too_expensive``) and the store's own errors."""
    store = context.open_store_if_exists()
    if store is None:
        return []
    with store:
        return readside.list_summaries(store, parsed, all_items=all_items)


def _focus(store: Store | None, typed: str) -> Focus:
    if store is None:
        return Focus("none")
    try:
        found = readside.find_work_ids(store.conn, typed)
    except readside.CommandError:  # not a key: the preflight refuses these, so never here
        return Focus("none")
    if not found:
        return Focus("none")
    if len(found) > 1:
        return Focus("ambiguous", candidates=tuple(found))
    return Focus("found", found[0])


def read_snapshot(
    context: HasStore,
    parsed: query.Query | None,
    *,
    all_items: bool = False,
    focus: str | None = None,
) -> Snapshot:
    """``read_rows`` plus, when the result is empty, how many items the store holds and how many
    the age rule and the query hid, and, with ``focus``, the lookup of that key (the Lookup rule of
    ``show`` without the ``sites resolve`` fallback), all in one connection."""
    store = context.open_store_if_exists()
    if store is None:
        return Snapshot([], focus=None if focus is None else Focus("none"))
    with store:
        rows = readside.list_summaries(store, parsed, all_items=all_items)
        found = None if focus is None else _focus(store, focus)
        if rows:
            return Snapshot(rows, focus=found)
        everything = len(readside.list_summaries(store, None, all_items=True))
        visible = (
            everything if all_items else len(readside.list_summaries(store, None, all_items=False))
        )
        return Snapshot(
            rows,
            total=everything,
            hidden_by_age=max(0, everything - visible),
            hidden_by_query=max(0, visible - len(rows)),
            focus=found,
        )


def read_detail(context: HasStore, work_id: str) -> dict[str, Any] | None:
    """The object ``show`` prints for the item with this exact id, or ``None`` when the store has
    none or the item is gone."""
    store = context.open_store_if_exists()
    if store is None:
        return None
    with store:
        return readside.work_detail(store, work_id)
