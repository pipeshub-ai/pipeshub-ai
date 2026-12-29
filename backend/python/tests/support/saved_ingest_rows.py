"""No row may be left for a background job to finish: there are none yet.

Import ``saved_rows`` into a module of store tests and each of them fails that saves a row in the state ``deleting``,
whoever saves it: it watches the three stores, below every caller.
"""
from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

import pytest

from app.services.graph_db.arango.ingest_rows import ArangoIngestRows
from app.services.graph_db.neo4j.ingest_rows import Neo4jIngestRows
from app.services.graph_db.postgres.ingest_rows import PostgresIngestRows

if TYPE_CHECKING:
    from collections.abc import Iterator

    from app.connectors.sources.custom_source.model import LedgerRow


class SavedRows:
    def __init__(self) -> None:
        self.seen = 0
        self._left: list[LedgerRow] = []
        self._by_hand = False

    def saw(self, rows: list[LedgerRow]) -> None:
        self.seen += len(rows)
        if not self._by_hand:
            self._left += [row for row in rows if row.state == "deleting"]

    def take(self) -> list[tuple[str, str]]:
        """The rows left for a job so far, and forget them."""
        left, self._left = self._left, []
        return [(row.entity, row.external_id) for row in left]

    @contextmanager
    def by_hand(self) -> Iterator[None]:
        """The test itself writes such a row, to see what the rest does with it."""
        self._by_hand = True
        try:
            yield
        finally:
            self._by_hand = False


@pytest.fixture(autouse=True)
def saved_rows() -> Iterator[SavedRows]:
    watched = SavedRows()
    with pytest.MonkeyPatch.context() as patched:
        for store in (ArangoIngestRows, Neo4jIngestRows, PostgresIngestRows):
            save = store.save_rows

            async def watch(self: Any, tx: str, org_id: str, rows: Any, _save: Any = save) -> None:  # noqa: ANN401
                watched.saw(list(rows))
                await _save(self, tx, org_id, rows)

            patched.setattr(store, "save_rows", watch)
        yield watched
    assert watched.take() == [], "saved in the state deleting, and no job will finish it"
