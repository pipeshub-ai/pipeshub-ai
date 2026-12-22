"""The GitLab git cache looks stored records up by blob id alone (``repos._blob_state`` and ``repos._holders``), so each
field it filters on has a single-field index: a composite one does not serve a lookup by one of its fields on Neo4j."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

LOOKUPS = [
    (CollectionNames.RECORDS.value, "Record", "externalRevisionId"),
    (CollectionNames.CODE_FILES.value, "Codefiles", "fileHash"),
]


@pytest.mark.parametrize(("_collection", "label", "field"), LOOKUPS)
def test_neo4j_declares_the_blob_lookup_index(_collection: str, label: str, field: str) -> None:
    provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    declared = [s for s in provider._generate_performance_indexes() if s.endswith(f"FOR (n:{label}) ON (n.{field})")]
    assert len(declared) == 1


@pytest.mark.parametrize(("collection", "_label", "field"), LOOKUPS)
async def test_arango_declares_the_blob_lookup_index_without_holding_writes(collection: str, _label: str, field: str) -> None:
    provider = ArangoHTTPProvider(logger=MagicMock(spec=logging.Logger), config_service=MagicMock())
    provider.http_client = AsyncMock()
    await provider._ensure_indexes()
    (call,) = [c for c in provider.http_client.ensure_persistent_index.await_args_list
               if c.args[0] == collection and list(c.args[1]) == [field]]
    assert call.kwargs.get("in_background") is True
