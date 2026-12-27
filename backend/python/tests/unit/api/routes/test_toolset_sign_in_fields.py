"""A user's sign-in to an action holds only the fields the toolset asks people for when they
sign in. A setup field (``usage: CONFIGURE``, such as the server address) belongs to whoever set
the action up, so a sign-in that sends one is refused by name. A credential update that leaves a
sign-in field out keeps its stored value: sending a new token keeps the email it is used with.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from tests.support.bound_org import bind_test_org
from tests.support.in_memory_config import InMemoryConfigService

if TYPE_CHECKING:
    from collections.abc import Iterator
    from types import ModuleType

FIELDS = [
    {"name": "baseUrl", "fieldType": "URL", "usage": "CONFIGURE"},
    {"name": "email", "fieldType": "TEXT", "usage": "AUTHENTICATE"},
    {"name": "apiToken", "fieldType": "PASSWORD", "usage": "AUTHENTICATE", "isSecret": True},
    {"name": "label", "fieldType": "TEXT"},
]
INSTANCE = {
    "_id": "i1", "orgId": "o1", "createdBy": "admin", "instanceName": "Jira", "toolsetType": "jira",
    "authType": "API_TOKEN", "auth": {"baseUrl": "https://acme.atlassian.net"},
}
STORED = {
    "isAuthenticated": True, "authType": "API_TOKEN", "instanceId": "i1", "toolsetType": "jira",
    "auth": {"email": "me@acme.com", "apiToken": "old-token", "label": "eu"}, "credentials": {},
}


@pytest.fixture
def toolsets() -> ModuleType:
    # The routes module only loads cleanly once app.edition_config is imported first.
    import app.edition_config  # noqa: F401
    from app.api.routes import toolsets as module

    return module


@pytest.fixture(autouse=True)
def _bound_org() -> Iterator[str]:
    """The auth middleware binds the verified token's org; these tests call the route functions directly."""
    yield from bind_test_org("o1")


def _request(body: dict) -> MagicMock:
    request = MagicMock()
    request.state.user = {"userId": "u1", "orgId": "o1"}
    request.query_params.getlist.return_value = []
    request.body = AsyncMock(return_value=json.dumps(body).encode())
    return request


def _config_service() -> InMemoryConfigService:
    config_service = InMemoryConfigService()
    config_service.set_config = AsyncMock(wraps=config_service.set_config)
    return config_service


def _saved_auth(config_service: InMemoryConfigService) -> dict:
    return config_service.set_config.await_args.args[1]["auth"]


class TestSignInRefusesSetupFields:
    @pytest.mark.parametrize(
        "base_url", ["https://other.atlassian.net", "http://127.0.0.1:3000/"], ids=["another-site", "loopback"],
    )
    async def test_authenticate_refuses_the_server_address_by_name(self, toolsets: ModuleType, base_url: str) -> None:
        config_service = _config_service()
        auth = {"email": "me@acme.com", "apiToken": "t", "baseUrl": base_url}
        with (
            patch.object(toolsets, "_find_instance", AsyncMock(return_value=dict(INSTANCE))),
            patch.object(toolsets, "_declared_schema_fields", return_value=FIELDS),
            pytest.raises(HTTPException) as exc,
        ):
            await toolsets.authenticate_toolset_instance("i1", _request({"auth": auth}), config_service=config_service)

        assert exc.value.status_code == 400
        assert exc.value.detail.endswith(": baseUrl")
        config_service.set_config.assert_not_awaited()

    async def test_credentials_update_refuses_the_server_address(self, toolsets: ModuleType) -> None:
        config_service = _config_service()
        with (
            patch.object(toolsets, "_instance_for_credential_update", AsyncMock(return_value=dict(INSTANCE))),
            patch.object(toolsets, "_declared_schema_fields", return_value=FIELDS),
            pytest.raises(HTTPException) as exc,
        ):
            await toolsets.update_toolset_credentials(
                "i1", _request({"auth": {"apiToken": "t", "baseUrl": "https://other.atlassian.net"}}),
                config_service=config_service,
            )

        assert exc.value.status_code == 400
        assert "baseUrl" in exc.value.detail
        config_service.set_config.assert_not_awaited()

    async def test_sign_in_fields_are_saved(self, toolsets: ModuleType) -> None:
        config_service = _config_service()
        with (
            patch.object(toolsets, "_find_instance", AsyncMock(return_value=dict(INSTANCE))),
            patch.object(toolsets, "_declared_schema_fields", return_value=FIELDS),
        ):
            result = await toolsets.authenticate_toolset_instance(
                "i1", _request({"auth": {"email": "me@acme.com", "apiToken": "t", "label": "us"}}),
                config_service=config_service,
            )

        assert result["isAuthenticated"] is True
        assert _saved_auth(config_service) == {"email": "me@acme.com", "apiToken": "t", "label": "us"}


class TestCredentialsUpdateKeepsOmittedFields:
    async def _put(self, toolsets: ModuleType, auth: dict, stored: dict = STORED) -> InMemoryConfigService:
        from app.agents.constants.toolset_constants import get_toolset_config_path

        config_service = _config_service()
        config_service.values[get_toolset_config_path("i1", "u1")] = stored
        with (
            patch.object(toolsets, "_instance_for_credential_update", AsyncMock(return_value=dict(INSTANCE))),
            patch.object(toolsets, "_declared_schema_fields", return_value=FIELDS),
        ):
            result = await toolsets.update_toolset_credentials("i1", _request({"auth": auth}), config_service=config_service)
        assert result["status"] == "success"
        return config_service

    async def test_a_new_token_keeps_the_stored_email(self, toolsets: ModuleType) -> None:
        config_service = await self._put(toolsets, {"apiToken": "new-token"})

        assert _saved_auth(config_service) == {"email": "me@acme.com", "apiToken": "new-token", "label": "eu"}

    async def test_a_field_sent_empty_is_cleared(self, toolsets: ModuleType) -> None:
        config_service = await self._put(toolsets, {"apiToken": "new-token", "label": ""})

        assert _saved_auth(config_service) == {"email": "me@acme.com", "apiToken": "new-token", "label": ""}

    async def test_a_stored_field_the_sign_in_does_not_ask_for_is_not_carried(self, toolsets: ModuleType) -> None:
        stored = {**STORED, "auth": {**STORED["auth"], "tokenUrl": "https://x"}}
        config_service = await self._put(toolsets, {"apiToken": "new-token"}, stored)

        assert _saved_auth(config_service) == {"email": "me@acme.com", "apiToken": "new-token", "label": "eu"}
