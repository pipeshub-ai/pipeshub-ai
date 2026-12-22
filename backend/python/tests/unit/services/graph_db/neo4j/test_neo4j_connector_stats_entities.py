"""``get_connector_stats`` on Neo4j reads a stage state per record only for a caller that asks for the entities counts."""
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import Connectors
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider


def _provider(app_type: str, rows: list[dict]) -> Neo4jProvider:
    p = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    p.client = AsyncMock()
    p.client.execute_query = AsyncMock(side_effect=[[{"type": app_type}], rows])
    return p


@pytest.mark.asyncio
@pytest.mark.parametrize("app_type", ["DRIVE", Connectors.KNOWLEDGE_BASE.value])
async def test_the_stage_state_lookup_is_left_out_when_not_asked_for(app_type: str) -> None:
    rows = [{"recordType": "FILE", "indexingStatus": "COMPLETED", "extractionStatus": "FAILED", "entitiesStatus": None, "cnt": 3}]
    p = _provider(app_type, rows)

    stats = (await p.get_connector_stats("o1", "c1", include_entities=False))["data"]["stats"]

    query = p.client.execute_query.call_args.args[0]
    assert "OPTIONAL MATCH" not in query and "s.status" not in query
    assert "null AS entitiesStatus" in query
    assert "WITH DISTINCT r" in query
    assert (stats["total"], stats["indexingStatus"]["COMPLETED"], stats["extractionStatus"]["FAILED"]) == (3, 3, 3)
    assert sum(stats["entitiesStatus"].values()) == 0


@pytest.mark.asyncio
async def test_the_entities_state_is_read_by_default() -> None:
    p = _provider("DRIVE", [{"recordType": "FILE", "indexingStatus": "COMPLETED", "entitiesStatus": "COMPLETED", "cnt": 2}])

    stats = (await p.get_connector_stats("o1", "c1"))["data"]["stats"]

    query = p.client.execute_query.call_args.args[0]
    assert "{id: r.virtualRecordId + ':' + r.contentRev + ':entities'}" in query
    assert "s.status AS entitiesStatus" in query
    assert stats["entitiesStatus"]["COMPLETED"] == 2
