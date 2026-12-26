"""The graph answers which connectors and record groups reach a named entity,
as it does for taxonomy nodes and people.

Connector cleanup asks this before deleting an entity point that looks
exclusive to the deleted connector (``EntityVectorStore._rewrite_still_reached``),
and the entity index rebuild reads it to project points. A named entity left
out reads as reached by nothing, so a point other connectors' records still
mention would be deleted.
"""

from unittest.mock import AsyncMock, MagicMock

from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider


def _provider(rows: list[dict]) -> Neo4jProvider:
    p = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    p.client = AsyncMock()
    p.client.execute_query = AsyncMock(return_value=rows)
    return p


async def test_named_entity_membership_comes_from_its_mention_edges() -> None:
    p = _provider([{"id": "n1", "connector_ids": ["c1", "c2"], "group_ids": ["g1"]}])

    result = await p.get_taxonomy_entity_membership(
        [{"id": "n1", "type": "named_entity"}, {"id": "n2", "type": "named_entity"}], "org1",
    )

    assert result == {
        ("named_entity", "n1"): {"connectorIds": ["c1", "c2"], "recordGroupIds": ["g1"]},
        ("named_entity", "n2"): {"connectorIds": [], "recordGroupIds": []},
    }
    (call,) = p.client.execute_query.call_args_list
    query = call.args[0]
    assert "MATCH (e:NamedEntity {id: ref.id})" in query
    assert "OPTIONAL MATCH (rec:Record)-[:MENTIONS_ENTITY]->(e)" in query
    assert "rec.orgId = $org_id AND coalesce(rec.isDeleted, false) = false" in query
