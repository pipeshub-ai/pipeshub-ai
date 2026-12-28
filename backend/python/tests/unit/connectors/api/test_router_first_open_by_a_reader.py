"""The first request that needs a connector builds it, whoever sends it.

A process keeps a limited number of connectors in memory (``CONNECTOR_CACHE_MAX``), and drops one whose settings are saved.
Building it stores that its connection test passed. That is the connector's own state: a reader who opens a file in it, or
the indexer, may not edit the connector and must still get the file. The rights are the edition's own registry's; only the
graph is a stand-in.
"""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.edition_config  # noqa: F401 - the router loads cleanly only after this
from app.connectors.api import router as routes
from app.core.org_context import for_org
from app.edition_services import get_connector_registry_cls
from app.services.graph_db.common.app_visibility import CREDENTIALS_REVOKED_AT

ORG = "o1"
CONNECTOR = "c1"


def _graph(stored: dict[str, Any]) -> AsyncMock:
    """A store with one connector; a write changes it."""
    graph = AsyncMock()

    async def update_if(key: str, _collection: str, updates: dict[str, Any], *_: object, **__: object) -> bool:
        assert key == CONNECTOR
        stored.update(updates)
        return True

    graph.get_document.side_effect = lambda key, *_, **__: dict(stored) if key == CONNECTOR else None
    graph.is_connector_in_org.return_value = True
    graph.has_connector_share_access.return_value = False
    graph.update_node_fields_if.side_effect = update_if
    return graph


async def _open(stored: dict[str, Any], *, user_id: str, is_admin: bool) -> None:
    """``user_id`` opens a file of the connector on a process that has not built it yet, and the process keeps it."""
    connector = MagicMock(
        init=AsyncMock(return_value=True), test_connection_and_access=AsyncMock(return_value=True), last_action_items=None,
    )
    graph = _graph(stored)
    container = MagicMock(connectors_map={})
    registry = get_connector_registry_cls()(container)
    registry._get_graph_provider = AsyncMock(return_value=graph)
    with (
        for_org(ORG, job="test"),
        patch.object(routes, "resolve_config_service", return_value=AsyncMock()),
        patch.object(routes, "build_graph_data_store", return_value=MagicMock()),
        patch.object(routes, "notify_connector_permissions_changed", AsyncMock()),
        patch.object(routes.ConnectorFactory, "create_connector", AsyncMock(return_value=connector)),
    ):
        got = await routes._get_streaming_connector(
            container=container, connector_id=CONNECTOR, connector_instance=dict(stored), connector_registry=registry,
            graph_provider=graph, user_id=user_id, org_id=ORG, is_admin=is_admin, logger=logging.getLogger("app.test.first_open"),
        )
    assert container.connectors_map == {CONNECTOR: got} and got is connector


@pytest.mark.parametrize("scope", ["personal", "team"])
@pytest.mark.parametrize(("user_id", "is_admin"), [
    ("alice", False), ("rita", False), ("boss", True), ("", True),
], ids=["its creator", "a reader", "an admin", "the indexer"])
async def test_whoever_opens_a_file_first_gets_it_and_the_connector_is_kept(scope: str, user_id: str, is_admin: bool) -> None:
    stored = {"_key": CONNECTOR, "id": CONNECTOR, "orgId": ORG, "type": "KB", "name": "Handbook", "scope": scope,
              "createdBy": "alice", "isActive": True, CREDENTIALS_REVOKED_AT: 5}

    await _open(stored, user_id=user_id, is_admin=is_admin)

    assert (stored["isAuthenticated"], stored[CREDENTIALS_REVOKED_AT]) == (True, None)
