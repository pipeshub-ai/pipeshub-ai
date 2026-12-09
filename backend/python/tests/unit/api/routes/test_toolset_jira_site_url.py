"""A Jira Cloud toolset sends an email and API token to its site URL, so the client refuses any
site that is not Atlassian. That refusal used to come only when an agent built the client: every
save answered 200 and the toolset then dropped out of agent runs. Each save that carries a site
URL now refuses it the same way, with the same message.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from tests.support.bound_org import bind_test_org

if TYPE_CHECKING:
    from collections.abc import Iterator
    from types import ModuleType

MESSAGE = "The Jira Cloud site URL must be your Atlassian site, like https://your-company.atlassian.net"
BAD_SITE = "https://jira.example.com"
GOOD_SITE = "https://acme.atlassian.net"
FIELDS = [
    {"name": "baseUrl", "fieldType": "URL"},
    {"name": "email", "fieldType": "TEXT"},
    {"name": "apiToken", "fieldType": "PASSWORD"},
]
INSTANCE = {
    "_id": "i1", "orgId": "o1", "createdBy": "u1", "instanceName": "Jira", "toolsetType": "jira",
    "authType": "API_TOKEN", "auth": {"baseUrl": GOOD_SITE},
}


@pytest.fixture(autouse=True)
def _bound_org() -> Iterator[str]:
    """The auth middleware binds the verified token's org; these tests call the route functions directly."""
    yield from bind_test_org("o1")


@pytest.fixture
def toolsets() -> ModuleType:
    # The routes module only loads cleanly once app.edition_config is imported first.
    import app.edition_config  # noqa: F401
    from app.api.routes import toolsets as module

    return module


def _request(body: dict) -> MagicMock:
    request = MagicMock()
    request.state.user = {"userId": "u1", "orgId": "o1"}
    request.query_params.getlist.return_value = []
    request.body = AsyncMock(return_value=json.dumps(body).encode())
    request.app.state.toolset_registry.get_toolset_metadata.return_value = {
        "supported_auth_types": ["OAUTH", "API_TOKEN"], "tools": [],
    }
    return request


def _config_service() -> MagicMock:
    config_service = MagicMock()
    config_service.get_config = AsyncMock(return_value=None)
    config_service.set_config = AsyncMock()
    return config_service


def _assert_refused(exc: pytest.ExceptionInfo[HTTPException], config_service: MagicMock) -> None:
    assert exc.value.status_code == 400
    assert exc.value.detail == MESSAGE
    config_service.set_config.assert_not_awaited()


class TestCreate:
    @pytest.mark.parametrize("scope", [None, "personal"], ids=["org", "personal"])
    async def test_a_site_that_is_not_atlassian_is_refused(self, toolsets: ModuleType, scope: str | None) -> None:
        config_service = _config_service()
        body = {"instanceName": "Jira", "toolsetType": "jira", "authType": "API_TOKEN",
                "authConfig": {"baseUrl": BAD_SITE}, **({"scope": scope} if scope else {})}
        with (
            patch.object(toolsets, "_check_user_is_admin", AsyncMock(return_value=True)),
            patch.object(toolsets, "_load_instances_for_mutation", AsyncMock(return_value=[])),
            patch.object(toolsets, "_create_personal_instance", AsyncMock()) as personal,
            pytest.raises(HTTPException) as exc,
        ):
            await toolsets.create_toolset_instance(_request(body), config_service=config_service)

        _assert_refused(exc, config_service)
        personal.assert_not_awaited()

    async def test_an_atlassian_site_is_saved(self, toolsets: ModuleType) -> None:
        config_service = _config_service()
        body = {"instanceName": "Jira", "toolsetType": "jira", "authType": "API_TOKEN",
                "authConfig": {"baseUrl": GOOD_SITE}}
        with (
            patch.object(toolsets, "_check_user_is_admin", AsyncMock(return_value=True)),
            patch.object(toolsets, "_load_instances_for_mutation", AsyncMock(return_value=[])),
            patch.object(toolsets, "_secret_auth_fields", return_value=set()),
        ):
            result = await toolsets.create_toolset_instance(_request(body), config_service=config_service)

        assert result["status"] == "success"

    async def test_jira_data_center_keeps_its_private_address(self, toolsets: ModuleType) -> None:
        config_service = _config_service()
        body = {"instanceName": "Jira DC", "toolsetType": "jiradatacenter", "authType": "API_TOKEN",
                "authConfig": {"baseUrl": "http://jira.corp.internal:8080"}}
        with (
            patch.object(toolsets, "_check_user_is_admin", AsyncMock(return_value=True)),
            patch.object(toolsets, "_load_instances_for_mutation", AsyncMock(return_value=[])),
            patch.object(toolsets, "_secret_auth_fields", return_value=set()),
        ):
            result = await toolsets.create_toolset_instance(_request(body), config_service=config_service)

        assert result["status"] == "success"


class TestUpdate:
    async def test_org_update_refuses_a_site_that_is_not_atlassian(self, toolsets: ModuleType) -> None:
        config_service = _config_service()
        with (
            patch.object(toolsets, "_get_user_context", return_value={"user_id": "u1", "org_id": "o1"}),
            patch.object(toolsets.toolset_store, "get_personal_instance", AsyncMock(return_value=None)),
            patch.object(toolsets, "_check_user_is_admin", AsyncMock(return_value=True)),
            patch.object(toolsets, "_load_instances_for_mutation", AsyncMock(return_value=[dict(INSTANCE)])),
            patch.object(toolsets, "_declared_schema_fields", return_value=FIELDS),
            pytest.raises(HTTPException) as exc,
        ):
            await toolsets.update_toolset_instance(
                "i1", _request({"authConfig": {"baseUrl": BAD_SITE}}), config_service=config_service,
            )

        _assert_refused(exc, config_service)

    async def test_personal_update_refuses_a_site_that_is_not_atlassian(self, toolsets: ModuleType) -> None:
        config_service = _config_service()
        instance = {**INSTANCE, "scope": "personal"}
        with (
            patch.object(toolsets, "_declared_schema_fields", return_value=FIELDS),
            patch.object(toolsets, "_validated_personal_settings", AsyncMock(side_effect=lambda _r, _t, _a, s: s)),
            patch.object(toolsets.toolset_store, "save_personal_instance", AsyncMock(return_value=True)) as save,
            pytest.raises(HTTPException) as exc,
        ):
            await toolsets._update_personal_instance(
                _request({"authConfig": {"baseUrl": BAD_SITE}}), instance, config_service,
            )

        assert (exc.value.status_code, exc.value.detail) == (400, MESSAGE)
        save.assert_not_awaited()


class TestCredentialSaves:
    """A user's or an agent's saved credentials may carry the site URL too."""

    AUTH = {"email": "me@acme.com", "apiToken": "token", "baseUrl": BAD_SITE}

    async def test_user_authenticate(self, toolsets: ModuleType) -> None:
        config_service = _config_service()
        with (
            patch.object(toolsets, "_find_instance", AsyncMock(return_value=dict(INSTANCE))),
            patch.object(toolsets, "_declared_schema_fields", return_value=FIELDS),
            pytest.raises(HTTPException) as exc,
        ):
            await toolsets.authenticate_toolset_instance("i1", _request({"auth": self.AUTH}), config_service=config_service)

        _assert_refused(exc, config_service)

    async def test_user_credentials_update(self, toolsets: ModuleType) -> None:
        config_service = _config_service()
        with (
            patch.object(toolsets, "_instance_for_credential_update", AsyncMock(return_value=dict(INSTANCE))),
            patch.object(toolsets, "_declared_schema_fields", return_value=FIELDS),
            pytest.raises(HTTPException) as exc,
        ):
            await toolsets.update_toolset_credentials("i1", _request({"auth": self.AUTH}), config_service=config_service)

        _assert_refused(exc, config_service)

    async def test_agent_authenticate(self, toolsets: ModuleType) -> None:
        config_service = _config_service()
        with (
            patch.object(toolsets, "_require_agent_edit_access", AsyncMock()),
            patch.object(toolsets, "_load_toolset_instances", AsyncMock(return_value=[dict(INSTANCE)])),
            patch.object(toolsets, "_declared_schema_fields", return_value=FIELDS),
            pytest.raises(HTTPException) as exc,
        ):
            await toolsets.authenticate_agent_toolset(
                "a1", "i1", _request({"auth": self.AUTH}), config_service=config_service,
            )

        _assert_refused(exc, config_service)

    async def test_agent_credentials_update(self, toolsets: ModuleType) -> None:
        config_service = _config_service()
        with (
            patch.object(toolsets, "_require_agent_edit_access", AsyncMock()),
            patch.object(toolsets, "_instance_for_credential_update", AsyncMock(return_value=dict(INSTANCE))),
            patch.object(toolsets, "_declared_schema_fields", return_value=FIELDS),
            pytest.raises(HTTPException) as exc,
        ):
            await toolsets.update_agent_toolset_credentials(
                "a1", "i1", _request({"auth": self.AUTH}), config_service=config_service,
            )

        _assert_refused(exc, config_service)

    async def test_credentials_without_a_site_are_saved(self, toolsets: ModuleType) -> None:
        config_service = _config_service()
        with (
            patch.object(toolsets, "_find_instance", AsyncMock(return_value=dict(INSTANCE))),
            patch.object(toolsets, "_declared_schema_fields", return_value=FIELDS),
        ):
            result = await toolsets.authenticate_toolset_instance(
                "i1", _request({"auth": {"email": "me@acme.com", "apiToken": "token"}}), config_service=config_service,
            )

        assert result["isAuthenticated"] is True
