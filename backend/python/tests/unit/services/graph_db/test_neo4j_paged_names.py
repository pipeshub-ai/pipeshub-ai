"""The names a paged read writes into its Cypher text (a collection's label, the filtered properties, the sort field, the returned fields) are
letters, digits and underscores: a name that carries anything else is refused before any statement runs, so the text of the read stays in a closed set."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider


def _provider(execute: AsyncMock) -> Neo4jProvider:
    provider = Neo4jProvider(logger=logging.getLogger("tests.neo4j_paged_names"), config_service=MagicMock())
    provider.client = MagicMock()
    provider.client.execute_query = execute
    return provider


@pytest.mark.parametrize("call", [
    {"filters": {"indexingStatus = 'x' OR n.a": "QUEUED"}},
    {"filters": {"a": 1}, "sort_field": "id DESC, n.x"},
    {"return_fields": ["id) DETACH DELETE (n"]},
    {"filters": {"a b": 1}, "after_key": "", "sort_field": "_key"},
])
async def test_a_name_that_carries_cypher_is_refused_before_any_statement_runs(call: dict) -> None:
    execute = AsyncMock(return_value=[])
    with pytest.raises(ValueError, match="not a property or label name"):
        await _provider(execute).get_documents_paginated("records", limit=5, **call)
    execute.assert_not_awaited()


async def test_plain_names_are_read_as_before() -> None:
    execute = AsyncMock(return_value=[])
    await _provider(execute).get_documents_paginated(
        "records", limit=5, filters={"connectorId": "c", "indexingStatus": "QUEUED"}, sort_field="_key", after_key="", return_fields=["_key", "recordName"])
    assert execute.await_count == 1
