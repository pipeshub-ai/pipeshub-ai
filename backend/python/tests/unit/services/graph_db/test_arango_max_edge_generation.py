"""``max_edge_generation`` on ArangoDB writes the edge collection and the filter keys into its AQL text, so both are checked first.

The values travel as bind variables. The keys of ``filters`` and the collection name are text: only the build counter's own three keys and a
mapped edge collection may reach it, as on Neo4j; anything else is refused before a statement is built.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.config.constants.neo4j import EDGE_COLLECTION_TO_RELATIONSHIP
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider

RELATIONS = CollectionNames.RECORD_LINKS.value
FILTERS = {"source": "code_graph", "orgId": "o1", "recordGroupId": "g1"}


def _provider(rows: list | None = None) -> ArangoHTTPProvider:
    p = ArangoHTTPProvider(logger=MagicMock(), config_service=MagicMock())
    p.http_client = MagicMock()
    p.http_client.execute_aql = AsyncMock(return_value=rows if rows is not None else [3])
    return p


@pytest.mark.asyncio
async def test_the_statement_names_the_collection_and_binds_every_value() -> None:
    p = _provider([7])
    assert await p.max_edge_generation(RELATIONS, FILTERS) == 7
    query = p.http_client.execute_aql.call_args.args[0]
    bind_vars = p.http_client.execute_aql.call_args.kwargs["bind_vars"]
    assert f"FOR edge IN {RELATIONS}" in query and "g1" not in query and bind_vars["filter_recordGroupId"] == "g1"


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["x == 1 REMOVE edge IN edges //", "recordGroupId == 1 OR true", "unknownKey", ""])
async def test_a_filter_key_outside_the_allowlist_raises_before_any_statement_is_sent(key: str) -> None:
    p = _provider()
    with pytest.raises(ValueError, match="filter"):
        await p.max_edge_generation(RELATIONS, {**FILTERS, key: "x"})
    p.http_client.execute_aql.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("edge_collection", ["anything", "records REMOVE doc IN records //", ""])
async def test_an_edge_collection_outside_the_mapping_raises_before_any_statement_is_sent(edge_collection: str) -> None:
    p = _provider()
    with pytest.raises(ValueError, match="edge collection"):
        await p.max_edge_generation(edge_collection, FILTERS)
    p.http_client.execute_aql.assert_not_called()


@pytest.mark.asyncio
async def test_every_mapped_edge_collection_and_the_builds_own_keys_are_accepted() -> None:
    for edge_collection in (*EDGE_COLLECTION_TO_RELATIONSHIP, RELATIONS):
        p = _provider([2])
        assert await p.max_edge_generation(edge_collection, {"source": "code_graph", "orgId": "o1"}) == 2
