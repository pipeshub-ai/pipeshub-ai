"""``get_nodes_by_field_prefix(return_fields=...)`` returns only those fields, so a
caller listing a whole repo's paths does not pull every row's full document; and a
scoped code-file prefix read hints the scope's index (CG05)."""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

ROW = {"_key": "rec-1", "filePath": "src/a.py"}


async def test_arango_returns_only_the_fields_asked_for() -> None:
    p = ArangoHTTPProvider(logger=MagicMock(spec=logging.Logger), config_service=MagicMock())
    p.http_client = AsyncMock()
    p.http_client.execute_aql = AsyncMock(return_value=[ROW])
    rows = await p.get_nodes_by_field_prefix("codeFiles", "filePath", "src/",
                                             return_fields=["_key", "filePath"])
    assert rows == [ROW]
    query = p.http_client.execute_aql.call_args.args[0]
    assert "RETURN {_key: doc._key, filePath: doc.filePath}" in query

    await p.get_nodes_by_field_prefix("codeFiles", "filePath", "src/")
    assert "RETURN doc" in p.http_client.execute_aql.call_args.args[0]


async def test_neo4j_returns_only_the_fields_asked_for() -> None:
    p = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    p.client = AsyncMock()
    p.client.execute_query = AsyncMock(return_value=[ROW])
    rows = await p.get_nodes_by_field_prefix("codeFiles", "filePath", "src/",
                                             return_fields=["_key", "filePath"])
    assert [(r.get("_key"), r.get("filePath")) for r in rows] == [("rec-1", "src/a.py")]
    query = p.client.execute_query.call_args.args[0]
    assert "n.id AS _key" in query and "n.filePath AS filePath" in query


async def test_an_empty_projection_returns_no_fields_and_an_id_is_rebuilt() -> None:
    """`return_fields=[]` is a projection, not "everything"; Neo4j has no `_id` property,
    so the handle Arango returns is rebuilt from the collection and the key."""
    arango = ArangoHTTPProvider(logger=MagicMock(spec=logging.Logger), config_service=MagicMock())
    arango.http_client = AsyncMock()
    arango.http_client.execute_aql = AsyncMock(return_value=[{}])
    await arango.get_nodes_by_field_prefix("codeFiles", "filePath", "src/", return_fields=[])
    assert "RETURN {}" in arango.http_client.execute_aql.call_args.args[0]

    neo = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    neo.client = AsyncMock()
    neo.client.execute_query = AsyncMock(return_value=[{"_id": "rec-1"}])
    assert await neo.get_nodes_by_field_prefix("codeFiles", "filePath", "src/",
                                               return_fields=["_id"]) == [{"_id": "codeFiles/rec-1"}]
    assert "n.id AS _id" in neo.client.execute_query.call_args.args[0]
    neo.client.execute_query = AsyncMock(return_value=[{"_": None}])
    assert await neo.get_nodes_by_field_prefix("codeFiles", "filePath", "src/", return_fields=[]) == [{}]


async def test_arango_hints_the_scope_index_whose_fields_end_in_the_path() -> None:
    p = ArangoHTTPProvider(logger=MagicMock(spec=logging.Logger), config_service=MagicMock())
    p.http_client = AsyncMock()
    p.http_client.execute_aql = AsyncMock(return_value=[])
    p.http_client.get_indexes = AsyncMock(return_value=[
        {"type": "persistent", "fields": ["orgId", "filePath", "connectorId", "recordGroupId"], "name": "path_first", "sparse": False},
        {"type": "persistent", "fields": ["orgId", "connectorId", "filePath"], "name": "conn_path", "sparse": False},
        {"type": "persistent", "fields": ["orgId", "connectorId", "recordGroupId", "filePath"], "name": "group_path", "sparse": False}])

    async def sent(filters: dict) -> tuple[str, dict]:
        await p.get_nodes_by_field_prefix("codeFiles", "filePath", "src/", filters=filters, return_fields=["_key", "filePath"])
        return p.http_client.execute_aql.call_args.args[0], p.http_client.execute_aql.call_args.kwargs["bind_vars"]

    query, bind_vars = await sent({"orgId": "o", "connectorId": "c"})
    assert "indexHint: @prefix_index" in query and bind_vars["prefix_index"] == "conn_path"
    assert (await sent({"orgId": "o", "connectorId": "c", "recordGroupId": "g"}))[1]["prefix_index"] == "group_path"
    assert "indexHint" not in (await sent({"orgId": "o"}))[0]


async def test_arango_reads_unhinted_when_the_index_list_cannot_be_read() -> None:
    """The hint only speeds the read up: a failed index lookup leaves it unhinted rather than unanswered; the read's own failure still raises."""
    p = ArangoHTTPProvider(logger=MagicMock(spec=logging.Logger), config_service=MagicMock())
    p.http_client = AsyncMock()
    p.http_client.execute_aql = AsyncMock(return_value=[ROW])
    p.http_client.get_indexes = AsyncMock(side_effect=ConnectionError("index list down"))
    filters = {"orgId": "o", "connectorId": "c"}
    assert await p.get_nodes_by_field_prefix("codeFiles", "filePath", "src/", filters=filters, raise_on_error=True) == [ROW]
    assert "indexHint" not in p.http_client.execute_aql.call_args.args[0]

    p.http_client.execute_aql = AsyncMock(side_effect=ConnectionError("aql down"))
    try:
        await p.get_nodes_by_field_prefix("codeFiles", "filePath", "src/", filters=filters, raise_on_error=True)
    except ConnectionError as error:
        assert str(error) == "aql down"
    else:
        raise AssertionError("the read's own failure must propagate")
