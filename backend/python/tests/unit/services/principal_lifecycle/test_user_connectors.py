"""A deactivated user's personal connectors stop, and their per-user keys on team connectors go."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from app.connectors.core.base import user_access
from app.services.principal_lifecycle.user_connectors import (
    disable_personal_connectors,
    org_connector_ids,
    personal_connectors_of,
)
from tests.unit.services.principal_lifecycle.support import FakeGraph, FakeKv

ORG = "org-1"


def _world() -> FakeGraph:
    g = FakeGraph()
    g.put("apps", "c-on", orgId=ORG, type="Google Drive", scope="personal", createdBy="u1", isActive=True)
    g.put("apps", "c-off", orgId=ORG, type="Local Folder", scope="personal", createdBy="u1", isActive=False)
    g.put("apps", "kb", orgId=ORG, type="KB", scope="personal", createdBy="u1", isActive=True)
    g.put("apps", "team", orgId=ORG, type="Jira", scope="team", createdBy="u1", isActive=True)
    g.put("apps", "other", orgId=ORG, type="Gmail", scope="personal", createdBy="u2", isActive=True)
    return g


async def test_disable_publishes_one_app_disabled_per_active_personal_connector() -> None:
    producer = AsyncMock()
    producer.send_message = AsyncMock(return_value=True)
    assert await disable_personal_connectors(_world(), producer, ORG, "u1") == 1
    call = producer.send_message.await_args
    assert call.kwargs["topic"] == "entity-events" and call.kwargs["key"] == "c-on"
    payload = call.kwargs["message"]["payload"]
    assert call.kwargs["message"]["eventType"] == "appDisabled"
    assert payload["connectorId"] == "c-on" and payload["apps"] == ["googledrive"]


async def test_kb_not_disabled() -> None:
    found = {a["_key"] for a in await personal_connectors_of(_world(), ORG, "u1")}
    assert found == {"c-on", "c-off"}
    assert "kb" not in await org_connector_ids(_world(), ORG)


async def test_failed_send_raises() -> None:
    producer = AsyncMock()
    producer.send_message = AsyncMock(return_value=False)
    with pytest.raises(RuntimeError):
        await disable_personal_connectors(_world(), producer, ORG, "u1")


async def test_delete_user_everywhere_removes_connection_invite_links_signin() -> None:
    kv = FakeKv({
        user_access.connection_path("c1", "u1"): {"token": "t", "status": "active", "connectedAt": 1},
        user_access.invite_path("c1", "u1"): {"userId": "u1"},
        user_access.sign_in_path("c1", "u1"): {"state": "s"},
        user_access.connection_path("c1", "u2"): {"token": "t2", "status": "active", "connectedAt": 1},
    })
    kv.keys[user_access._link_key("c1", "u1")] = {"x": 1}
    removed = await user_access.delete_user_everywhere(kv, ["c1", "c2"], "u1")
    assert removed == 1
    left = {k for k in kv.keys if "/removed/" not in k}
    assert left == {user_access.connection_path("c1", "u2")}
    assert any(k.startswith(user_access.removals_prefix("c1") + "u1/") for k in kv.keys)
    assert await user_access.delete_user_everywhere(kv, ["c1"], "u1") == 0
