"""A custom source's rows are not graph data: an install without one copies as before, and one with a custom source is
refused, since the copy would leave its rows behind."""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from app.config.constants.arangodb import CollectionNames
from app.config.constants.neo4j import collection_to_label
from app.migrations.graph_to_pg.model import EDGE, NODE, edge_row, node_row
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


async def test_preflight_refuses_while_rows_of_a_removed_source_are_left(monkeypatch) -> None:
    """The rows name files still to be deleted: on both stores, by name, and no accept list covers it."""
    for held, codes in ((0, []), (3, ["custom_source_removal"])):
        async def aql(query: str, bind: dict, held: int = held, **_: Any) -> list:  # noqa: ANN401
            return [held if bind.get("@c") == "ingestUploads" else 0] if "LENGTH" in query else []
        client = AsyncMock()
        client.execute_aql.side_effect = aql
        client.collection_exists.side_effect = lambda name, **_: name == "ingestUploads"      # an older source has not made the others
        problems = await arango.ArangoReader(client).preflight("o1")
        assert [(p.code, p.keys) for p in problems] == [(c, ()) for c in codes]

        r, label = _reader(), collection_to_label("ingestUploads")

        async def read(query: str, held: int = held, label: str = label, **_: Any) -> list[dict[str, Any]]:  # noqa: ANN401
            return [{"n": held if "MATCH (n)" in query or f"`{label}`" in query else 0}] if "RETURN count(" in query else []
        monkeypatch.setattr(r, "_read", read)
        assert [(p.code, p.keys) for p in await r.preflight("o1")] == [(c, ()) for c in codes]


def test_a_person_a_pen_and_a_grant_keep_every_field_of_the_door() -> None:
    door = {"pushOpenFor": "u", "pushCheck": "c", "pushOwnerAccount": "u", "pushOwnerLife": "l", "pushAddresses": ["a@x"]}
    stamps = {"createdAtTimestamp": 1, "updatedAtTimestamp": 1}
    for row, kept in ((node_row("users", {"_key": "k", "userId": "u", **door}), door),
                      (node_row("person", {"_key": "p", "orgId": "o1", "pushAddress": "a@x", **stamps}), {"pushAddress": "a@x"}),
                      (edge_row("permission", {"_from": "person/p", "_to": "records/r", "type": "USER", "pushAddress": "a@x"}), {"pushAddress": "a@x"}),
                      (node_row("apps", {"_key": "a", "accessLimit": "NONE"}), {"accessLimit": "NONE"})):
        assert kept.items() <= row.doc.items()
