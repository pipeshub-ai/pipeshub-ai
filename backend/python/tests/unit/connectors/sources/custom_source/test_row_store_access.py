"""How a custom source's rows are reached: the store of the provider's graph store, and the listed methods of the
transaction store that hand it the open transaction."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.core.base.data_store import graph_data_store as gds
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.ingest_rows import ingest_rows_for
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.graph_db.postgres.provider import PostgresGraphProvider


@pytest.mark.parametrize(("provider", "store"), [
    (Neo4jProvider, "Neo4jIngestRows"),
    (ArangoHTTPProvider, "ArangoIngestRows"),
    (PostgresGraphProvider, "PostgresIngestRows"),
])
def test_each_provider_has_its_row_store(provider: type, store: str) -> None:
    built = ingest_rows_for(object.__new__(provider))
    assert type(built).__name__ == store


def test_an_unknown_provider_has_none() -> None:
    with pytest.raises(TypeError):
        ingest_rows_for(object())


CALLS = [
    ("lock_ingest_rows", "lock_rows", ("o", "c", [])),
    ("save_ingest_rows", "save_rows", ("o", [])),
    ("delete_ingest_rows", "delete_rows", ("o", "c", [])),
    ("delete_ingest_uploads", "delete_uploads", ("o", "c", [])),
    ("delete_ingest_sessions", "delete_sessions", ("o", [], 1)),
    ("touch_ingest_source", "touch_source", ("o", "c", {})),
    ("save_ingest_details", "save_details", ("o", [])),
    ("add_ingest_uploads", "add_uploads", ("o", [])),
    ("move_ingest_upload", "move_upload", ("o", "c", "u", "waiting", "ready")),
    ("save_ingest_session", "save_session", ("o", None)),
]


@pytest.mark.parametrize("guarded", [False, True])
@pytest.mark.parametrize(("method", "call", "args"), CALLS, ids=[c[0] for c in CALLS])
async def test_the_listed_method_hands_over_the_transaction(
    monkeypatch: pytest.MonkeyPatch, method: str, call: str, args: tuple, guarded: bool,
) -> None:
    provider, rows = MagicMock(), AsyncMock()
    given: list[object] = []
    monkeypatch.setattr(gds, "ingest_rows_for", lambda p: given.append(p) or rows)
    store = gds.GraphTransactionStore(provider, "tx-1")
    if guarded:
        store.tracked, store.graph_provider = True, gds._GuardedProvider(provider)
    await getattr(store, method)(*args)
    assert given == [provider], "the store takes the provider itself, never the guard"
    getattr(rows, call).assert_awaited_once_with("tx-1", *args)
    assert method in gds.CLASSIFIED_WRITERS
