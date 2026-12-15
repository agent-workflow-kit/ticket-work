"""Where ``browse`` gets its rows: the read path of ``list`` (docs/design/browse-tui.md, Read
path), store only, nothing created, no lease, nothing written. No Textual import."""

from __future__ import annotations

from typing import Any, Protocol

from .. import query, readside
from ..store import Store


class HasStore(Protocol):
    def open_store_if_exists(self) -> Store | None: ...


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
