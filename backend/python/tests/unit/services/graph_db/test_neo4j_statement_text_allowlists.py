"""A paged read's sort field and a sync point update's label are written into Cypher text, so each is checked against an
explicit allowlist before anything is sent: any other value is refused, never interpolated."""
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider


def _provider() -> Neo4jProvider:
    p = Neo4jProvider(logger=MagicMock(spec=logging.Logger), config_service=MagicMock())
    p.client = AsyncMock()
    p.client.execute_query = AsyncMock(return_value=[])
    return p


@pytest.mark.asyncio
@pytest.mark.parametrize("sort_field", ["createdAt", "recordName", "updatedAtTimestamp", "createdAtTimestamp"])
async def test_a_paged_read_refuses_a_sort_field_off_the_allowlist(sort_field: str) -> None:
    p = _provider()
    with pytest.raises(ValueError, match="sort field"):
        await p.get_documents_paginated(CollectionNames.RECORDS.value, sort_field=sort_field)
    p.client.execute_query.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("sort_field", "order"), [("_key", "ORDER BY n.id ASC"), ("externalRecordId", "ORDER BY n.externalRecordId ASC")])
async def test_a_paged_read_orders_by_an_allowlisted_field(sort_field: str, order: str) -> None:
    p = _provider()
    await p.get_documents_paginated(CollectionNames.RECORDS.value, sort_field=sort_field, raise_on_error=True)
    assert order in p.client.execute_query.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("collection", [CollectionNames.RECORDS.value, "syncPoints) DETACH DELETE (x", "users"])
async def test_a_sync_point_update_refuses_any_other_collection(collection: str) -> None:
    p = _provider()
    with pytest.raises(ValueError, match="sync point collection"):
        await p.update_sync_point_if("k", {"rev": 1}, {"rev": 2}, collection)
    p.client.execute_query.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_sync_point_update_writes_the_sync_point_label() -> None:
    p = _provider()
    p.client.execute_query = AsyncMock(return_value=[{"updated": 1}])
    assert await p.update_sync_point_if("k", {"rev": 1}, {"rev": 2}, CollectionNames.SYNC_POINTS.value)
    assert "MATCH (sp:SyncPoint {syncPointKey: $key})" in p.client.execute_query.await_args.args[0]
