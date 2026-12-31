"""A connected app's token reaches only the family of sources its scopes name:
collections with ``kb:*``, connectors with ``connector:*``. The routes that serve
both accept either scope, then hold the token to the family of what they reached."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.api.scope_family import (
    CONNECTOR,
    KB,
    READ,
    REINDEX,
    ids_outside_family,
    node_family,
    origins_for_family,
    refuse_node_outside_family,
    refuse_uncovered_family,
)
from app.config.constants.arangodb import CollectionNames

DOCS: dict[tuple[str, str], dict[str, Any]] = {
    ("kb-1", CollectionNames.APPS.value): {"_key": "kb-1", "type": "KB"},
    ("rss-1", CollectionNames.APPS.value): {"_key": "rss-1", "type": "RSS"},
    ("kb-file", CollectionNames.RECORDS.value): {"_key": "kb-file", "connectorName": "KB", "connectorId": "kb-1"},
    ("rss-item", CollectionNames.RECORDS.value): {"_key": "rss-item", "connectorName": "RSS", "connectorId": "rss-1"},
    ("kb-folder-group", CollectionNames.RECORD_GROUPS.value): {"_key": "kb-folder-group", "connectorId": "kb-1"},
    ("jira-project", CollectionNames.RECORD_GROUPS.value): {"_key": "jira-project", "connectorName": "JIRA", "connectorId": "rss-1"},
    ("attachment", CollectionNames.RECORDS.value): {"_key": "attachment", "connectorName": "ATTACHMENTS"},
}


def _graph() -> Any:  # noqa: ANN401 - a stub of the provider
    graph = AsyncMock()
    graph.get_document.side_effect = lambda key, collection, **_: DOCS.get((key, collection))
    return graph


def _oauth(*scopes: str) -> dict[str, Any]:
    return {"isOAuth": True, "oauthScopes": list(scopes), "userId": "u", "orgId": "o"}


SESSION: dict[str, Any] = {"userId": "u", "orgId": "o"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("node_id", "family"),
    [
        ("kb-1", KB),
        ("rss-1", CONNECTOR),
        ("kb-file", KB),
        ("rss-item", CONNECTOR),
        ("kb-folder-group", KB),  # no connectorName: known by its app
        ("jira-project", CONNECTOR),
        ("attachment", None),  # chat content is neither family
        ("missing", None),
    ],
)
async def test_node_family(node_id: str, family: str | None) -> None:
    assert await node_family(_graph(), node_id) == family


@pytest.mark.asyncio
async def test_kb_read_token_cannot_read_a_connector_record() -> None:
    with pytest.raises(HTTPException) as refused:
        await refuse_node_outside_family(_oauth("kb:read"), _graph(), "rss-item", READ)
    assert refused.value.status_code == 403
    assert refused.value.detail == "Insufficient scope. Required: connector:read"


@pytest.mark.asyncio
async def test_connector_read_token_cannot_read_a_collection_file() -> None:
    with pytest.raises(HTTPException) as refused:
        await refuse_node_outside_family(_oauth("connector:read"), _graph(), "kb-file", READ)
    assert refused.value.status_code == 403
    assert refused.value.detail == "Insufficient scope. Required: kb:read"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("user", "node_id"),
    [
        (_oauth("kb:read"), "kb-file"),
        (_oauth("connector:read"), "rss-item"),
        (_oauth("kb:read", "connector:read"), "rss-item"),
        (_oauth("kb:read"), "attachment"),  # left to the route's own scope check
        (SESSION, "rss-item"),  # a session is never scope-restricted
    ],
)
async def test_family_named_by_the_token_is_read(user: dict[str, Any], node_id: str) -> None:
    await refuse_node_outside_family(user, _graph(), node_id, READ)


@pytest.mark.asyncio
async def test_a_session_asks_nothing_of_the_graph() -> None:
    graph = _graph()
    await refuse_node_outside_family(SESSION, graph, "rss-item", READ)
    assert await ids_outside_family(SESSION, graph, ["rss-item", "kb-file"], READ) == set()
    graph.get_document.assert_not_called()


def test_reindex_asks_kb_write_of_a_collection_and_connector_sync_of_a_connector() -> None:
    refuse_uncovered_family(_oauth("kb:write"), KB, REINDEX)
    refuse_uncovered_family(_oauth("connector:sync"), CONNECTOR, REINDEX)
    with pytest.raises(HTTPException) as refused:
        refuse_uncovered_family(_oauth("kb:write"), CONNECTOR, REINDEX)
    assert refused.value.detail == "Insufficient scope. Required: connector:sync"
    with pytest.raises(HTTPException):
        refuse_uncovered_family(_oauth("connector:sync"), KB, REINDEX)


@pytest.mark.asyncio
async def test_listing_rows_outside_the_family_are_named() -> None:
    rows = ["kb-1", "rss-1", "kb-file", "rss-item", "attachment"]
    assert await ids_outside_family(_oauth("kb:read"), _graph(), rows, READ) == {"rss-1", "rss-item"}
    assert await ids_outside_family(_oauth("connector:read"), _graph(), rows, READ) == {"kb-1", "kb-file"}
    assert await ids_outside_family(_oauth("kb:read", "connector:read"), _graph(), rows, READ) == set()


def test_knowledge_hub_origins_follow_the_family() -> None:
    assert origins_for_family(_oauth("kb:read"), READ) == ["COLLECTION"]
    assert origins_for_family(_oauth("connector:read"), READ) == ["CONNECTOR"]
    assert origins_for_family(_oauth("kb:read", "connector:read"), READ) is None
    assert origins_for_family(SESSION, READ) is None
