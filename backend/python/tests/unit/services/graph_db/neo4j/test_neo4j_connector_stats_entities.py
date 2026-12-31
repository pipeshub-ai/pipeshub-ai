"""``get_connector_stats`` on Neo4j reads a stage state per record only for a caller that asks for the entities counts."""
import re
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


@pytest.mark.asyncio
async def test_a_connectors_groups_are_found_by_its_id_and_walked_up_to_the_app() -> None:
    """A walk down from the App passes every record, which hangs from its group by the same relationship."""
    p = _provider("DRIVE", [])

    await p.get_connector_stats("o1", "c1", include_entities=False)

    call = p.client.execute_query.call_args
    query = call.args[0]
    assert "<-[:BELONGS_TO*" not in query
    assert "MATCH (g:RecordGroup {connectorId: $connector_id})" in query
    assert "coalesce(g.orgId, '') IN ['', $org_id]" in query
    assert "$connector_id IN [(g)-[:BELONGS_TO*1..10]->(a:App) | a.id]" in query
    assert (call.kwargs["parameters"]["connector_id"], call.kwargs["parameters"]["org_id"]) == ("c1", "o1")


@pytest.mark.asyncio
@pytest.mark.parametrize("include_entities", [True, False])
async def test_a_record_is_read_once_with_every_property_the_count_names(include_entities: bool) -> None:
    """A property left out of the map would read as null and put its records in the wrong count."""
    p = _provider("DRIVE", [])

    await p.get_connector_stats("o1", "c1", include_entities=include_entities)

    query = p.client.execute_query.call_args.args[0]
    head, rest = re.split(r"WITH r \{[^}]*\} AS r", query)
    read = set(re.findall(r"\.(\w+)", query[len(head):len(query) - len(rest)]))
    assert head.rstrip().endswith("WITH DISTINCT r")
    assert set(re.findall(r"\br\.(\w+)", rest)) <= read
    assert not re.search(r"\br\.\w", head)
