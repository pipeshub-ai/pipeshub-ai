"""A connector being deleted cannot be turned on or off, nor changed through a lock-guarded route.

Toggling it on set isActive on a half-deleted connector and sent appEnabled, which started the
connector against its source and re-queued records that the delete was removing.
"""

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.connectors.api.router import (
    _check_connector_not_locked,
    toggle_connector_instance,
)

_BETA_PATCH = "app.connectors.api.router.check_beta_connector_access"


def _request(body: dict[str, Any], instance: dict[str, Any]) -> MagicMock:
    req = MagicMock()
    req.state.user = {"userId": "u1", "orgId": "o1", "role": "admin"}
    req.headers = {}
    req.json = AsyncMock(return_value=body)
    container = MagicMock()
    container.logger.return_value = logging.getLogger("test")
    container.messaging_producer = AsyncMock()
    req.app.container = container
    registry = AsyncMock()
    registry.get_connector_instance = AsyncMock(return_value=instance)
    req.app.state.connector_registry = registry
    return req


def _deleting(**overrides: object) -> dict[str, Any]:
    return {
        "_key": "c1", "type": "Confluence", "scope": "team", "createdBy": "u1", "authType": "API_TOKEN",
        "isActive": False, "isAgentActive": False, "supportsAgent": True, "isConfigured": True,
        "appGroup": "Atlassian", "status": "DELETING", **overrides,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "instance"),
    [
        ({"type": "sync", "enabled": True}, _deleting()),
        ({"type": "sync", "enabled": False}, _deleting(isActive=True)),
        ({"type": "sync", "enabled": False}, _deleting()),  # already off: still refused, not "nothing to change"
        ({"type": "agent", "enabled": True}, _deleting()),
    ],
    ids=["sync-on", "sync-off", "sync-off-unchanged", "agent-on"],
)
async def test_a_toggle_on_a_connector_being_deleted_is_refused_before_any_write(
    body: dict[str, Any], instance: dict[str, Any],
) -> None:
    request = _request(body, instance)
    graph = AsyncMock()
    graph.get_document = AsyncMock(return_value={"_key": "o1", "accountType": "free"})

    with patch(_BETA_PATCH, new_callable=AsyncMock), pytest.raises(HTTPException) as refused:
        await toggle_connector_instance("c1", request, graph_provider=graph)

    assert refused.value.status_code == 409
    assert refused.value.detail == "This connector is being deleted."
    request.app.state.connector_registry.update_connector_instance.assert_not_awaited()
    graph.begin_transaction.assert_not_awaited()
    graph.update_node.assert_not_awaited()
    request.app.container.messaging_producer.send_message.assert_not_awaited()


def test_the_lock_guard_refuses_a_connector_being_deleted() -> None:
    with pytest.raises(HTTPException) as refused:
        _check_connector_not_locked({"status": "DELETING", "isLocked": False})

    assert refused.value.status_code == 409
    assert refused.value.detail == "This connector is being deleted."
    _check_connector_not_locked({"status": "IDLE", "isLocked": False})
