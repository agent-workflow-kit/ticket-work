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

from .. import durations, query, readside
from ..store import Store
from . import panel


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
    """One read of the list. ``rows`` are the rows of the query the read was given. ``universe``
    (when the read was made by ``read_snapshot``) is every row the retention rule shows, before any
    query, so a query typed later is evaluated in memory; ``aged_out`` is how many items the age
    rule hides from it (0 when finished items are shown). ``total``, ``hidden_by_age`` and
    ``hidden_by_query`` are only filled when ``rows`` is empty (they tell an empty store from an
    empty result); otherwise they are 0."""

    rows: list[dict[str, Any]]
    total: int = 0
    hidden_by_age: int = 0
    hidden_by_query: int = 0
    focus: Focus | None = None
    universe: list[dict[str, Any]] | None = None
    aged_out: int = 0


@dataclass
class Settings:
    """What the reads of a session depend on besides the store, set by the screen's thread before
    a read starts (a worker only reads it when it begins): the retention toggle ``a``."""

    all_items: bool = False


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
    """The rows of ``list`` for the query (``parsed`` None: all of them), the universe they come
    from, and, when the result is empty, how many items the store holds and how many the age rule
    and the query hid, and, with ``focus``, the lookup of that key (the Lookup rule of ``show``
    without the ``sites resolve`` fallback), all in one connection."""
    store = context.open_store_if_exists()
    if store is None:
        return Snapshot([], focus=None if focus is None else Focus("none"), universe=[])
    with store:
        moment = durations.now()  # one instant for the list, the age count and the query
        universe = readside.list_summaries(store, None, all_items=all_items, moment=moment)
        aged = 0 if all_items else readside.count_hidden_by_age(store, moment)
        found = None if focus is None else _focus(store, focus)
        # the screen evaluates its own query over the universe, so without one (every later read)
        # nothing is evaluated here
        rows = list(universe) if parsed is None else panel.select_rows(universe, parsed, "", moment)
        if rows:
            return Snapshot(rows, focus=found, universe=universe, aged_out=aged)
        return Snapshot(
            rows,
            total=len(universe) + aged,
            hidden_by_age=aged,
            hidden_by_query=len(universe),
            focus=found,
            universe=universe,
            aged_out=aged,
        )


def read_detail(context: HasStore, work_id: str) -> dict[str, Any] | None:
    """The object ``show`` prints for the item with this exact id, or ``None`` when the store has
    none or the item is gone."""
    store = context.open_store_if_exists()
    if store is None:
        return None
    with store:
        return readside.work_detail(store, work_id)
