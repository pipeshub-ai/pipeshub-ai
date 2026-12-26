"""``get_waiting_split_page`` forces the index it finds by its definition, whatever that index is named.

``ensureIndex`` answers an equivalent existing index under the name it already has, so a forced hint that names the default would fail on a
deployment that holds the index as ``custom_due`` and the sweep would skip the seek on every pass.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.exceptions.graph_db_exceptions import GraphIndexNotReady
from app.services.graph_db.arango.arango_http_provider import (
    _WAITING_SPLIT_INDEX_OF_KIND,
    _WAITING_SPLIT_INDEXES,
    ArangoHTTPProvider,
)

pytestmark = pytest.mark.asyncio


def _provider(indexes: list[dict]) -> tuple[ArangoHTTPProvider, AsyncMock]:
    provider = ArangoHTTPProvider.__new__(ArangoHTTPProvider)
    provider.logger = MagicMock()
    provider._index_names = {}
    provider._missing_index_said = set()
    provider.http_client = MagicMock()
    provider.http_client.get_indexes = AsyncMock(return_value=indexes)
    provider.http_client.execute_aql = AsyncMock(return_value=[])
    return provider, provider.http_client.execute_aql


def _definition(kind: str, name: str) -> dict:
    fields, sparse = _WAITING_SPLIT_INDEXES[_WAITING_SPLIT_INDEX_OF_KIND[kind]]
    return {"type": "persistent", "name": name, "fields": list(fields), "sparse": sparse}


@pytest.mark.parametrize("kind", ["due", "deferral", "upload"])
async def test_the_forced_hint_names_the_index_found_by_its_definition(kind: str) -> None:
    provider, execute = _provider([_definition(kind, "custom_name")])
    await provider.get_waiting_split_page("org-1", kind, "QUEUED", "c1" if kind != "deferral" else None, 10.0, None, 5)
    assert execute.await_args.args[1]["index"] == "custom_name", "the default name was forced although the index exists under another"
    assert CollectionNames.RECORDS.value in execute.await_args.args[1]["@records"]


@pytest.mark.parametrize("kind", ["due", "deferral", "upload"])
async def test_a_missing_index_skips_the_seek_for_the_pass(kind: str) -> None:
    provider, execute = _provider([])
    with pytest.raises(GraphIndexNotReady):
        await provider.get_waiting_split_page("org-1", kind, "QUEUED", "c1" if kind != "deferral" else None, 10.0, None, 5)
    execute.assert_not_awaited()
