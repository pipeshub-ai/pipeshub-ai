"""The graph answers which connectors and record groups reach a named entity,
as it does for taxonomy nodes and people (see the Neo4j twin of this test)."""

import logging
from unittest.mock import AsyncMock, MagicMock

from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider


async def test_named_entity_membership_comes_from_its_mention_edges() -> None:
    p = ArangoHTTPProvider(logger=MagicMock(spec=logging.Logger), config_service=MagicMock())
    p.http_client = AsyncMock()
    p.execute_query = AsyncMock(return_value=[{"id": "n1", "connectorIds": ["c1"], "recordGroupIds": ["g1"]}])

    result = await p.get_taxonomy_entity_membership(
        [{"id": "n1", "type": "named_entity"}, {"id": "n2", "type": "named_entity"}], "org1",
    )

    assert result == {
        ("named_entity", "n1"): {"connectorIds": ["c1"], "recordGroupIds": ["g1"]},
        ("named_entity", "n2"): {"connectorIds": [], "recordGroupIds": []},
    }
    (call,) = p.execute_query.await_args_list
    assert "FOR edge IN mentionsEntity" in call.args[0]
    assert 'CONCAT("namedEntities/", ref_id)' in call.args[0]
    assert "rec.orgId == @org_id AND rec.isDeleted != true" in call.args[0]
    assert call.kwargs["bind_vars"] == {"ref_ids": ["n1", "n2"], "org_id": "org1"}
