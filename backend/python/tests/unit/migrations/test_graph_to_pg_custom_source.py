"""A custom source's rows are not graph data: an install without one copies as before, and one with a custom source is
refused, since the copy would leave its rows behind."""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from app.config.constants.arangodb import CollectionNames
from app.config.constants.neo4j import collection_to_label
from app.migrations.graph_to_pg.model import EDGE, NODE
from app.migrations.graph_to_pg.ports import Stream
from app.migrations.graph_to_pg.readers import arango
from app.migrations.graph_to_pg.readers.neo4j import NOT_GRAPH, label_map
from app.migrations.graph_to_pg.stage import GraphStage, Stores
from app.services.graph_db.arango.arango_http_provider import NODE_COLLECTIONS
from tests.unit.migrations.test_graph_to_pg_neo4j import _reader

ROWS = [c.value for c in (CollectionNames.INGEST_LEDGER, CollectionNames.INGEST_DETAILS,
                          CollectionNames.INGEST_SESSIONS, CollectionNames.INGEST_UPLOADS)]


async def test_arango_leaves_the_row_collections_out_also_when_empty() -> None:
    client = AsyncMock()
    client.execute_aql.return_value = ["records", *ROWS]
    assert await arango.ArangoReader(client).streams() == [Stream(NODE, "records")]
    assert not set(ROWS) & {n for n, _ in NODE_COLLECTIONS}


async def test_neo4j_leaves_the_row_labels_out(monkeypatch) -> None:
    labels = [collection_to_label(c) for c in ROWS]
    assert set(labels) <= NOT_GRAPH.keys()
    assert not set(labels) & label_map().keys()
    r = _reader()

    async def read(query: str, **_: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        if "db.labels" in query:
            return [{"label": x} for x in ["Record", *labels]]
        return [{"t": "PERMISSION"}]
    monkeypatch.setattr(r, "_read", read)
    assert await r.streams() == [Stream(EDGE, "permission"), Stream(NODE, "records")]


def _stage(apps: list[dict]) -> tuple[GraphStage, AsyncMock, AsyncMock]:
    reader = SimpleNamespace(organizations=AsyncMock(return_value=["o1"]), preflight=AsyncMock(return_value=[]))
    find = AsyncMock(return_value=apps)
    source = SimpleNamespace(code_path_scope_pending=AsyncMock(return_value=False), get_nodes_by_filters=find)
    target = SimpleNamespace(get_all_orgs=AsyncMock(return_value=[{"_key": "o1"}]))
    db = SimpleNamespace(run=AsyncMock(return_value=[{"live": "o1"}]))
    return GraphStage(Stores(reader, source, target, db, None)), find, reader.preflight


async def test_preflight_refuses_while_a_custom_source_exists() -> None:
    stage, find, reader_preflight = _stage([{"_key": "crm", "type": "Custom Source"}])
    code, report, _ = await stage.preflight()
    assert code != 0
    assert [(p["code"], p["accepted"]) for p in report["problems"]] == [("custom_source", False)]
    assert find.await_args.args == ("apps", {"type": "Custom Source"})
    assert find.await_args.kwargs == {"raise_on_error": True}, "a read that failed must not pass as no custom source"


async def test_preflight_passes_without_one() -> None:
    stage, _, reader_preflight = _stage([])
    code, report, _ = await stage.preflight()
    assert (code, report["problems"]) == (0, [])
    reader_preflight.assert_awaited_once_with("o1")
