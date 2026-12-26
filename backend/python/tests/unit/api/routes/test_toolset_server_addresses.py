"""An org action may reach a server on a private network, but never an address the HTTP guard
refuses on every call (loopback, link-local, cloud metadata, a scheme other than http or https).
Such a save used to answer 200, and each later run then failed without saying why. The save now
refuses it, naming the field.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from tests.support.in_memory_config import InMemoryConfigService

if TYPE_CHECKING:
    from types import ModuleType

FIELDS = [
    {"name": "baseUrl", "fieldType": "URL", "usage": "CONFIGURE"},
    {"name": "apiToken", "fieldType": "PASSWORD", "usage": "AUTHENTICATE"},
]
INSTANCE = {
    "_id": "i1", "orgId": "o1", "createdBy": "u1", "instanceName": "Jira DC", "toolsetType": "jiradatacenter",
    "authType": "API_TOKEN", "auth": {"baseUrl": "https://jira.example.com"},
}
REFUSED = [
    "http://169.254.169.254/",
    "http://127.0.0.1:3000",
    "localhost:8080",
    "http://[::1]/",
    "http://0.0.0.0/",
]


@pytest.fixture
def toolsets() -> ModuleType:
    # The routes module only loads cleanly once app.edition_config is imported first.
    import app.edition_config  # noqa: F401
    from app.api.routes import toolsets as module

    return module


@pytest.fixture(autouse=True)
def _private_addresses_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PIPESHUB_BLOCK_PRIVATE_ADDRESSES", raising=False)


def _request(body: dict) -> MagicMock:
    request = MagicMock()
    request.state.user = {"userId": "u1", "orgId": "o1"}
    request.query_params.getlist.return_value = []
    request.body = AsyncMock(return_value=json.dumps(body).encode())
    request.app.state.toolset_registry.get_toolset_metadata.return_value = {
        "supported_auth_types": ["API_TOKEN"], "tools": [],
    }
    return request


def _config_service() -> InMemoryConfigService:
    config_service = InMemoryConfigService()
    config_service.set_config = AsyncMock(wraps=config_service.set_config)
    return config_service


async def _create(toolsets: ModuleType, base_url: str, config_service: InMemoryConfigService) -> dict:
    body = {"instanceName": "Jira DC", "toolsetType": "jiradatacenter", "authType": "API_TOKEN",
            "scope": "org", "authConfig": {"baseUrl": base_url}}
    with (
        patch.object(toolsets, "_check_user_is_admin", AsyncMock(return_value=True)),
        patch.object(toolsets, "_load_instances_for_mutation", AsyncMock(return_value=[])),
        patch.object(toolsets, "_declared_schema_fields", return_value=FIELDS),
        patch.object(toolsets, "_secret_auth_fields", return_value=set()),
    ):
        return await toolsets.create_toolset_instance(_request(body), config_service=config_service)


async def _save_without_compare(_org_id: str, _loaded: list, instances: list, config_service: InMemoryConfigService) -> None:
    await config_service.set_config("i", instances)


async def _update(toolsets: ModuleType, base_url: str, config_service: InMemoryConfigService) -> dict:
    with (
        patch.object(toolsets, "_get_user_context", return_value={"user_id": "u1", "org_id": "o1"}),
        patch.object(toolsets.toolset_store, "get_personal_instance", AsyncMock(return_value=None)),
        patch.object(toolsets, "_check_user_is_admin", AsyncMock(return_value=True)),
        patch.object(toolsets, "_load_instances_for_mutation", AsyncMock(return_value=[dict(INSTANCE)])),
        # The store's compare-and-set is not under test: the save goes straight to set_config.
        patch.object(toolsets, "_save_org_instances", AsyncMock(side_effect=_save_without_compare)),
        patch.object(toolsets, "_declared_schema_fields", return_value=FIELDS),
        patch.object(toolsets, "_secret_auth_fields", return_value=set()),
    ):
        return await toolsets.update_toolset_instance(
            "i1", _request({"authConfig": {"baseUrl": base_url}}), config_service=config_service,
        )


@pytest.mark.parametrize("save", [_create, _update], ids=["create", "update"])
class TestOrgInstanceAddress:
    @pytest.mark.parametrize("base_url", REFUSED)
    async def test_an_address_no_action_may_reach_is_refused(self, toolsets: ModuleType, save, base_url: str) -> None:
        config_service = _config_service()
        with pytest.raises(HTTPException) as exc:
            await save(toolsets, base_url, config_service)

        assert exc.value.status_code == 400
        assert exc.value.detail.startswith("baseUrl must not point to this server")
        config_service.set_config.assert_not_awaited()

    async def test_a_scheme_other_than_http_is_refused(self, toolsets: ModuleType, save) -> None:
        config_service = _config_service()
        with pytest.raises(HTTPException) as exc:
            await save(toolsets, "ftp://example.com", config_service)

        assert (exc.value.status_code, exc.value.detail) == (400, "baseUrl must be an http or https address.")
        config_service.set_config.assert_not_awaited()

    async def test_a_malformed_address_is_refused(self, toolsets: ModuleType, save) -> None:
        config_service = _config_service()
        with pytest.raises(HTTPException) as exc:
            await save(toolsets, "https://[::1", config_service)

        assert (exc.value.status_code, exc.value.detail) == (400, "baseUrl is not a valid address.")
        config_service.set_config.assert_not_awaited()

    @pytest.mark.parametrize("base_url", ["http://10.0.0.5:8080", "https://jira.corp.internal", "jira.example.com"])
    async def test_a_private_or_public_server_is_saved(self, toolsets: ModuleType, save, base_url: str) -> None:
        config_service = _config_service()
        result = await save(toolsets, base_url, config_service)

        assert result["status"] == "success"
        assert result["instance"]["auth"]["baseUrl"] == base_url
        saved = json.dumps([c.args for c in config_service.set_config.await_args_list], default=str)
        assert json.dumps(base_url) in saved

    async def test_a_private_server_is_refused_while_the_deployment_blocks_them(
        self, toolsets: ModuleType, save, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("PIPESHUB_BLOCK_PRIVATE_ADDRESSES", "true")
        config_service = _config_service()
        with pytest.raises(HTTPException) as exc:
            await save(toolsets, "http://10.0.0.5:8080", config_service)

        assert exc.value.status_code == 400
        assert "PIPESHUB_BLOCK_PRIVATE_ADDRESSES" in exc.value.detail
        config_service.set_config.assert_not_awaited()
