"""``max_edge_generation`` on Neo4j names the repo's group index in a hint.

Without a hint the planner, on a database whose statistics do not yet say the index is selective, chose a scan of the whole
relationship index and filtered it (seen on CI); at a large repo that reads every link of every organisation after every full sync. The
hint is the contract; the integration test checks the plan on a real server.
"""
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

RELATIONS = CollectionNames.RECORD_LINKS.value
FILTERS = {"source": "code_graph", "orgId": "o1", "recordGroupId": "g1"}


def _provider(rows: list[dict]) -> Neo4jProvider:
    p = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    p.client = AsyncMock()
    p.client.execute_query = AsyncMock(return_value=rows)
    return p


@pytest.mark.asyncio
async def test_the_statement_hints_the_group_index_when_it_filters_by_group() -> None:
    p = _provider([{"generation": 7}])
    assert await p.max_edge_generation(RELATIONS, FILTERS) == 7
    query = p.client.execute_query.call_args.args[0]
    assert "USING INDEX rel:RECORD_LINK(recordGroupId)" in query
    assert query.index("USING INDEX") > query.index("MATCH") and query.index("USING INDEX") < query.index("WHERE")


@pytest.mark.asyncio
async def test_without_a_group_filter_there_is_no_hint_to_satisfy() -> None:
    p = _provider([])
    assert await p.max_edge_generation(RELATIONS, {"source": "code_graph", "orgId": "o1"}) == 0
    assert "USING INDEX" not in p.client.execute_query.call_args.args[0]


@pytest.mark.asyncio
async def test_a_group_index_that_is_not_ready_falls_back_to_the_unhinted_statement() -> None:
    from neo4j.exceptions import Neo4jError
    refused = Neo4jError._hydrate_neo4j(code="Neo.ClientError.Schema.IndexNotFound", message="refused")
    p = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    p.client = AsyncMock()
    p.client.execute_query = AsyncMock(side_effect=[refused, [{"generation": 4}]])
    assert await p.max_edge_generation(RELATIONS, FILTERS) == 4
    hinted, unhinted = (c.args[0] for c in p.client.execute_query.call_args_list)
    assert "USING INDEX" in hinted and "USING INDEX" not in unhinted
