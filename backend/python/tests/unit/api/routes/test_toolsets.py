"""Tests for app.api.routes.toolsets helper functions, models, and exceptions."""
import json
import logging
import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlparse

import pytest
from fastapi import HTTPException

from app.utils.env_flags import CONTROL_PLANE_CREDENTIALS
from tests.support.agent_admin import caller_administers_the_org
from tests.support.bound_org import bind_test_org
from tests.support.config_double import bridge_cas

OAUTH_APP_SAVE_FAILED = "Failed to save the OAuth app. Please try again."


def oauth_app_save_failure() -> HTTPException:
    """What _create_or_update_toolset_oauth_config raises when it can't save the OAuth app."""
    exc = HTTPException(status_code=500, detail=OAUTH_APP_SAVE_FAILED)
    exc.__cause__ = RuntimeError("store write failed")
    return exc


def assert_oauth_app_save_failed(exc: pytest.ExceptionInfo[HTTPException]) -> None:
    assert (exc.value.status_code, exc.value.detail) == (500, OAUTH_APP_SAVE_FAILED)
    assert exc.value.__cause__ is not None


@pytest.fixture(autouse=True)
def _credential_instance_and_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    """The credential handlers look the instance and its declared fields up in the
    registry. These tests are about what the handlers do once they have them; the
    lookups themselves are covered in test_toolset_credential_fields.py.

    Set with monkeypatch, not patch: a test that re-patches these with monkeypatch is then
    undone in order. With patch, monkeypatch (set up first by conftest) undid last and put
    this stub back on the module for every later test on the worker."""
    monkeypatch.setattr(
        "app.api.routes.toolsets._declared_auth_fields",
        MagicMock(return_value={"apiToken", "username", "password", "email", "baseUrl"}),
    )
    monkeypatch.setattr(
        "app.api.routes.toolsets._instance_for_credential_update",
        AsyncMock(return_value={"_id": "i1", "orgId": "o1", "authType": "API_TOKEN", "toolsetType": "jira"}),
    )

# ---------------------------------------------------------------------------
# Custom Exceptions
# ---------------------------------------------------------------------------

class TestToolsetError:
    def test_base_error(self) -> None:
        from app.api.routes.toolsets import ToolsetError
        e = ToolsetError("something broke", 500)
        assert e.status_code == 500
        assert e.detail == "something broke"

    def test_default_status_code(self) -> None:
        from app.api.routes.toolsets import ToolsetError
        e = ToolsetError("oops")
        assert e.status_code == 500


class TestToolsetNotFoundError:
    def test_message_and_status(self) -> None:
        from app.api.routes.toolsets import ToolsetNotFoundError
        e = ToolsetNotFoundError("jira")
        assert e.status_code == 404
        assert e.detail == "Toolset not found in registry"


class TestToolsetConfigNotFoundError:
    def test_message_and_status(self) -> None:
        from app.api.routes.toolsets import ToolsetConfigNotFoundError
        e = ToolsetConfigNotFoundError("slack")
        assert e.status_code == 404
        assert "slack" in e.detail
        assert "not configured" in e.detail


class TestToolsetAlreadyExistsError:
    def test_message_and_status(self) -> None:
        from app.api.routes.toolsets import ToolsetAlreadyExistsError
        e = ToolsetAlreadyExistsError("jira")
        assert e.status_code == 409
        assert "already configured" in e.detail


class TestToolsetInUseError:
    def test_single_agent(self) -> None:
        from app.api.routes.toolsets import ToolsetInUseError
        e = ToolsetInUseError("jira", ["Agent A"])
        assert e.status_code == 409
        assert "Agent A" in e.detail
        assert "Cannot delete" in e.detail

    def test_multiple_agents(self) -> None:
        from app.api.routes.toolsets import ToolsetInUseError
        e = ToolsetInUseError("jira", ["Agent A", "Agent B"])
        assert e.status_code == 409
        assert "2 agents" in e.detail

    def test_many_agents_truncated(self) -> None:
        from app.api.routes.toolsets import MAX_AGENT_NAMES_DISPLAY, ToolsetInUseError
        agents = [f"Agent {i}" for i in range(MAX_AGENT_NAMES_DISPLAY + 3)]
        e = ToolsetInUseError("jira", agents)
        assert "and 3 more" in e.detail


class TestInvalidAuthConfigError:
    def test_message_and_status(self) -> None:
        from app.api.routes.toolsets import InvalidAuthConfigError
        e = InvalidAuthConfigError("missing client ID")
        assert e.status_code == 400
        assert "missing client ID" in e.detail


class TestOAuthConfigError:
    def test_message_and_status(self) -> None:
        from app.api.routes.toolsets import OAuthConfigError
        e = OAuthConfigError("token URL invalid")
        assert e.status_code == 400
        assert "token URL invalid" in e.detail


# ---------------------------------------------------------------------------
# Validation Functions
# ---------------------------------------------------------------------------

class TestValidateNonEmptyString:
    def test_valid_string(self) -> None:
        from app.api.routes.toolsets import _validate_non_empty_string
        result = _validate_non_empty_string("  hello  ", "name")
        assert result == "hello"

    def test_empty_string_raises(self) -> None:
        from app.api.routes.toolsets import _validate_non_empty_string
        with pytest.raises(HTTPException) as exc:
            _validate_non_empty_string("", "field")
        assert exc.value.status_code == 400

    def test_whitespace_string_raises(self) -> None:
        from app.api.routes.toolsets import _validate_non_empty_string
        with pytest.raises(HTTPException):
            _validate_non_empty_string("   ", "field")

    def test_none_raises(self) -> None:
        from app.api.routes.toolsets import _validate_non_empty_string
        with pytest.raises(HTTPException):
            _validate_non_empty_string(None, "field")

    def test_non_string_raises(self) -> None:
        from app.api.routes.toolsets import _validate_non_empty_string
        with pytest.raises(HTTPException):
            _validate_non_empty_string(123, "field")

    def test_false_value_raises(self) -> None:
        from app.api.routes.toolsets import _validate_non_empty_string
        with pytest.raises(HTTPException):
            _validate_non_empty_string(0, "field")


class TestValidateList:
    def test_valid_list(self) -> None:
        from app.api.routes.toolsets import _validate_list
        result = _validate_list([1, 2, 3], "items")
        assert result == [1, 2, 3]

    def test_empty_list_allowed(self) -> None:
        from app.api.routes.toolsets import _validate_list
        result = _validate_list([], "items")
        assert result == []

    def test_none_returns_empty_when_allow_empty(self) -> None:
        from app.api.routes.toolsets import _validate_list
        result = _validate_list(None, "items", allow_empty=True)
        assert result == []

    def test_none_raises_when_not_allow_empty(self) -> None:
        from app.api.routes.toolsets import _validate_list
        with pytest.raises(HTTPException) as exc:
            _validate_list(None, "items", allow_empty=False)
        assert exc.value.status_code == 400
        assert "required" in exc.value.detail

    def test_non_list_raises(self) -> None:
        from app.api.routes.toolsets import _validate_list
        with pytest.raises(HTTPException) as exc:
            _validate_list("not a list", "items")
        assert "must be a list" in exc.value.detail

    def test_dict_raises(self) -> None:
        from app.api.routes.toolsets import _validate_list
        with pytest.raises(HTTPException):
            _validate_list({"a": 1}, "items")

    def test_int_raises(self) -> None:
        from app.api.routes.toolsets import _validate_list
        with pytest.raises(HTTPException):
            _validate_list(42, "items")


class TestValidateDict:
    def test_valid_dict(self) -> None:
        from app.api.routes.toolsets import _validate_dict
        result = _validate_dict({"key": "val"}, "config")
        assert result == {"key": "val"}

    def test_empty_dict_allowed(self) -> None:
        from app.api.routes.toolsets import _validate_dict
        result = _validate_dict({}, "config")
        assert result == {}

    def test_none_returns_empty_when_allow_empty(self) -> None:
        from app.api.routes.toolsets import _validate_dict
        result = _validate_dict(None, "config", allow_empty=True)
        assert result == {}

    def test_none_raises_when_not_allow_empty(self) -> None:
        from app.api.routes.toolsets import _validate_dict
        with pytest.raises(HTTPException) as exc:
            _validate_dict(None, "config", allow_empty=False)
        assert exc.value.status_code == 400
        assert "required" in exc.value.detail

    def test_non_dict_raises(self) -> None:
        from app.api.routes.toolsets import _validate_dict
        with pytest.raises(HTTPException) as exc:
            _validate_dict([1, 2], "config")
        assert "must be an object" in exc.value.detail

    def test_string_raises(self) -> None:
        from app.api.routes.toolsets import _validate_dict
        with pytest.raises(HTTPException):
            _validate_dict("not a dict", "config")


# ---------------------------------------------------------------------------
# _has_oauth_credentials
# ---------------------------------------------------------------------------

class TestHasOauthCredentialsValueTypes:
    def test_empty_dict(self) -> None:
        from app.api.routes.toolsets import _has_oauth_credentials
        assert _has_oauth_credentials({}) is False

    def test_none(self) -> None:
        from app.api.routes.toolsets import _has_oauth_credentials
        assert _has_oauth_credentials(None) is False

    def test_not_a_dict(self) -> None:
        from app.api.routes.toolsets import _has_oauth_credentials
        assert _has_oauth_credentials("string") is False

    def test_only_infrastructure_fields(self) -> None:
        from app.api.routes.toolsets import _has_oauth_credentials
        config = {
            "type": "OAUTH",
            "redirectUri": "http://localhost",
            "scopes": ["read"],
            "authorizeUrl": "https://example.com/auth",
            "tokenUrl": "https://example.com/token",
        }
        assert _has_oauth_credentials(config) is False

    def test_has_client_id(self) -> None:
        from app.api.routes.toolsets import _has_oauth_credentials
        config = {"clientId": "abc123"}
        assert _has_oauth_credentials(config) is True

    def test_has_client_secret(self) -> None:
        from app.api.routes.toolsets import _has_oauth_credentials
        config = {"clientSecret": "secret"}
        assert _has_oauth_credentials(config) is True

    def test_has_tenant_id(self) -> None:
        from app.api.routes.toolsets import _has_oauth_credentials
        config = {"tenantId": "tenant-abc"}
        assert _has_oauth_credentials(config) is True

    def test_empty_string_values_ignored(self) -> None:
        from app.api.routes.toolsets import _has_oauth_credentials
        # Only truly empty strings are ignored by the string branch,
        # but whitespace-only strings fall through to the elif and are
        # considered truthy (not in (None, "", [], {}))
        config = {"clientId": "", "clientSecret": ""}
        assert _has_oauth_credentials(config) is False

    def test_whitespace_only_string_is_truthy(self) -> None:
        from app.api.routes.toolsets import _has_oauth_credentials
        # "  " is not in (None, "", [], {}), so the elif branch returns True
        config = {"clientId": "  "}
        assert _has_oauth_credentials(config) is True

    def test_none_values_ignored(self) -> None:
        from app.api.routes.toolsets import _has_oauth_credentials
        config = {"clientId": None, "extra": None}
        assert _has_oauth_credentials(config) is False

    def test_empty_list_and_dict_ignored(self) -> None:
        from app.api.routes.toolsets import _has_oauth_credentials
        config = {"field1": [], "field2": {}}
        assert _has_oauth_credentials(config) is False

    def test_non_string_truthy_value(self) -> None:
        from app.api.routes.toolsets import _has_oauth_credentials
        config = {"customField": 42}
        assert _has_oauth_credentials(config) is True

    def test_boolean_true_value(self) -> None:
        from app.api.routes.toolsets import _has_oauth_credentials
        config = {"isEnabled": True}
        assert _has_oauth_credentials(config) is True

    def test_mixed_infra_and_credentials(self) -> None:
        from app.api.routes.toolsets import _has_oauth_credentials
        config = {
            "type": "OAUTH",
            "redirectUri": "http://localhost",
            "clientId": "my-client",
        }
        assert _has_oauth_credentials(config) is True


# ---------------------------------------------------------------------------
# get_oauth_credentials_for_toolset
# ---------------------------------------------------------------------------

class TestGetOauthCredentialsForToolset:
    @pytest.mark.asyncio
    async def test_empty_config_raises(self) -> None:
        from app.api.routes.toolset_resolvers import get_oauth_credentials_for_toolset
        with pytest.raises(ValueError, match="required"):
            await get_oauth_credentials_for_toolset({}, AsyncMock())

    @pytest.mark.asyncio
    async def test_none_config_raises(self) -> None:
        from app.api.routes.toolset_resolvers import get_oauth_credentials_for_toolset
        with pytest.raises(ValueError, match="required"):
            await get_oauth_credentials_for_toolset(None, AsyncMock())

    @pytest.mark.asyncio
    async def test_legacy_auth_credentials_returned(self) -> None:
        """When auth config already has clientId/clientSecret, return as-is."""
        from app.api.routes.toolset_resolvers import get_oauth_credentials_for_toolset
        config = {
            "auth": {
                "clientId": "legacy-id",
                "clientSecret": "legacy-secret",
                "tenantId": "tenant-1",
            },
            "toolsetType": "jira",
        }
        result = await get_oauth_credentials_for_toolset(config, AsyncMock())
        assert result["clientId"] == "legacy-id"
        assert result["clientSecret"] == "legacy-secret"
        assert result["tenantId"] == "tenant-1"

    @pytest.mark.asyncio
    async def test_legacy_with_client_id_alt_name(self) -> None:
        """Handles client_id (underscore style) in auth config."""
        from app.api.routes.toolset_resolvers import get_oauth_credentials_for_toolset
        config = {
            "auth": {
                "client_id": "alt-id",
                "client_secret": "alt-secret",
            },
            "toolsetType": "slack",
        }
        result = await get_oauth_credentials_for_toolset(config, AsyncMock())
        assert result["client_id"] == "alt-id"

    @pytest.mark.asyncio
    async def test_missing_toolset_type_raises(self) -> None:
        from app.api.routes.toolset_resolvers import get_oauth_credentials_for_toolset
        config = {"auth": {}, "oauthConfigId": "cfg-1"}
        with pytest.raises(ValueError, match="Toolset type not found"):
            await get_oauth_credentials_for_toolset(config, AsyncMock())

    @pytest.mark.asyncio
    async def test_missing_oauth_config_id_fetches_from_instance(self) -> None:
        """When oauthConfigId missing but instanceId present, fetches from instance."""
        from app.api.routes.toolset_resolvers import get_oauth_credentials_for_toolset

        config_service = AsyncMock()

        async def mock_get_config(path, default=None, use_cache=True):
            if path == "/services/toolset-instances":
                return [
                    {"_id": "inst-1", "oauthConfigId": "oauth-cfg-1"},
                ]
            elif "oauths/toolsets" in path:
                return [
                    {
                        "_id": "oauth-cfg-1",
                        "config": {"clientId": "fetched-id", "clientSecret": "fetched-secret"},
                    },
                ]
            return default

        config_service.get_config = mock_get_config
        bridge_cas(config_service)

        toolset_config = {
            "toolsetType": "google",
            "instanceId": "inst-1",
            "auth": {},
        }
        result = await get_oauth_credentials_for_toolset(toolset_config, config_service)
        assert result["clientId"] == "fetched-id"

    @pytest.mark.asyncio
    async def test_no_oauth_config_id_and_no_instance_raises(self) -> None:
        from app.api.routes.toolset_resolvers import get_oauth_credentials_for_toolset

        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=[])
        bridge_cas(config_service)

        toolset_config = {
            "toolsetType": "jira",
            "auth": {},
        }
        with pytest.raises(ValueError, match="No oauthConfigId"):
            await get_oauth_credentials_for_toolset(toolset_config, config_service)

    @pytest.mark.asyncio
    async def test_oauth_config_found_by_id(self) -> None:
        from app.api.routes.toolset_resolvers import get_oauth_credentials_for_toolset

        config_service = AsyncMock()

        async def mock_get_config(path, default=None, use_cache=True):
            if "oauths/toolsets" in path:
                return [
                    {
                        "_id": "cfg-1",
                        "config": {"clientId": "cid", "clientSecret": "cs", "tenantId": "t1"},
                    },
                    {
                        "_id": "cfg-2",
                        "config": {"clientId": "other", "clientSecret": "other"},
                    },
                ]
            return default

        config_service.get_config = mock_get_config
        bridge_cas(config_service)

        toolset_config = {
            "toolsetType": "microsoft",
            "oauthConfigId": "cfg-1",
            "auth": {},
        }
        result = await get_oauth_credentials_for_toolset(toolset_config, config_service)
        assert result["clientId"] == "cid"
        assert result["tenantId"] == "t1"

    @pytest.mark.asyncio
    async def test_oauth_config_not_found_raises(self) -> None:
        from app.api.routes.toolset_resolvers import get_oauth_credentials_for_toolset

        config_service = AsyncMock()

        async def mock_get_config(path, default=None, use_cache=True):
            if "oauths/toolsets" in path:
                return [{"_id": "other-cfg", "config": {"clientId": "x", "clientSecret": "y"}}]
            return default

        config_service.get_config = mock_get_config
        bridge_cas(config_service)

        toolset_config = {
            "toolsetType": "jira",
            "oauthConfigId": "missing-cfg",
            "auth": {},
        }
        with pytest.raises(ValueError, match="not found"):
            await get_oauth_credentials_for_toolset(toolset_config, config_service)

    @pytest.mark.asyncio
    async def test_invalid_format_raises(self) -> None:
        from app.api.routes.toolset_resolvers import get_oauth_credentials_for_toolset

        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value="not a list")
        bridge_cas(config_service)

        toolset_config = {
            "toolsetType": "jira",
            "oauthConfigId": "cfg-1",
            "auth": {},
        }
        with pytest.raises(ValueError, match="Invalid OAuth config format"):
            await get_oauth_credentials_for_toolset(toolset_config, config_service)

    @pytest.mark.asyncio
    async def test_empty_config_data_raises(self) -> None:
        from app.api.routes.toolset_resolvers import get_oauth_credentials_for_toolset

        config_service = AsyncMock()

        async def mock_get_config(path, default=None, use_cache=True):
            if "oauths/toolsets" in path:
                return [{"_id": "cfg-1", "config": {}}]
            return default

        config_service.get_config = mock_get_config
        bridge_cas(config_service)

        toolset_config = {
            "toolsetType": "jira",
            "oauthConfigId": "cfg-1",
            "auth": {},
        }
        with pytest.raises(ValueError, match="invalid or empty config"):
            await get_oauth_credentials_for_toolset(toolset_config, config_service)

    @pytest.mark.asyncio
    async def test_missing_client_secret_raises(self) -> None:
        from app.api.routes.toolset_resolvers import get_oauth_credentials_for_toolset

        config_service = AsyncMock()

        async def mock_get_config(path, default=None, use_cache=True):
            if "oauths/toolsets" in path:
                return [{"_id": "cfg-1", "config": {"clientId": "cid"}}]
            return default

        config_service.get_config = mock_get_config
        bridge_cas(config_service)

        toolset_config = {
            "toolsetType": "jira",
            "oauthConfigId": "cfg-1",
            "auth": {},
        }
        with pytest.raises(ValueError, match="missing clientId or clientSecret"):
            await get_oauth_credentials_for_toolset(toolset_config, config_service)

    @pytest.mark.asyncio
    async def test_general_exception_wraps(self) -> None:
        from app.api.routes.toolset_resolvers import get_oauth_credentials_for_toolset

        config_service = AsyncMock()
        config_service.get_config = AsyncMock(side_effect=RuntimeError("connection failed"))
        bridge_cas(config_service)

        toolset_config = {
            "toolsetType": "jira",
            "oauthConfigId": "cfg-1",
            "auth": {},
        }
        with pytest.raises(ValueError, match="Failed to retrieve OAuth credentials"):
            await get_oauth_credentials_for_toolset(toolset_config, config_service)


# ---------------------------------------------------------------------------
# get_toolset_by_id
# ---------------------------------------------------------------------------

class TestGetToolsetByIdLookup:
    @pytest.mark.asyncio
    async def test_found(self) -> None:
        from app.api.routes.toolset_resolvers import get_toolset_by_id
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=[
            {"_id": "inst-1", "name": "Jira"},
            {"_id": "inst-2", "name": "Slack"},
        ])
        bridge_cas(cs)
        result = await get_toolset_by_id("inst-1", cs)
        assert result["name"] == "Jira"

    @pytest.mark.asyncio
    async def test_not_found(self) -> None:
        from app.api.routes.toolset_resolvers import get_toolset_by_id
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=[
            {"_id": "inst-1", "name": "Jira"},
        ])
        bridge_cas(cs)
        result = await get_toolset_by_id("nonexistent", cs)
        assert result is None

    @pytest.mark.asyncio
    async def test_empty_instances(self) -> None:
        from app.api.routes.toolset_resolvers import get_toolset_by_id
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=[])
        bridge_cas(cs)
        result = await get_toolset_by_id("inst-1", cs)
        assert result is None

    @pytest.mark.asyncio
    async def test_exception_returns_none(self) -> None:
        from app.api.routes.toolset_resolvers import get_toolset_by_id
        cs = AsyncMock()
        cs.get_config = AsyncMock(side_effect=Exception("fail"))
        bridge_cas(cs)
        result = await get_toolset_by_id("inst-1", cs)
        assert result is None


# ---------------------------------------------------------------------------
# _get_user_context
# ---------------------------------------------------------------------------

class TestGetUserContextFromState:
    def test_valid_from_state(self) -> None:
        from app.api.routes.toolsets import _get_user_context
        request = MagicMock()
        request.state.user = {"userId": "u1", "orgId": "o1"}
        request.headers = {}
        ctx = _get_user_context(request)
        assert ctx["user_id"] == "u1"
        assert ctx["org_id"] == "o1"


# ---------------------------------------------------------------------------
# _get_registry
# ---------------------------------------------------------------------------

class TestGetRegistryFromApp:
    def test_returns_registry(self) -> None:
        from app.api.routes.toolsets import _get_registry
        mock_registry = MagicMock()
        request = MagicMock()
        request.app.state.toolset_registry = mock_registry
        result = _get_registry(request)
        assert result is mock_registry

    def test_missing_raises(self) -> None:
        from app.api.routes.toolsets import _get_registry
        request = MagicMock()
        request.app.state.toolset_registry = None
        with pytest.raises(HTTPException) as exc:
            _get_registry(request)
        assert exc.value.status_code == 500


# ---------------------------------------------------------------------------
# _get_graph_provider
# ---------------------------------------------------------------------------

class TestGetGraphProviderFromApp:
    def test_returns_provider(self) -> None:
        from app.api.routes.toolsets import _get_graph_provider
        mock_gp = MagicMock()
        request = MagicMock()
        request.app.state.graph_provider = mock_gp
        result = _get_graph_provider(request)
        assert result is mock_gp

    def test_missing_raises(self) -> None:
        from app.api.routes.toolsets import _get_graph_provider
        request = MagicMock()
        request.app.state.graph_provider = None
        with pytest.raises(HTTPException) as exc:
            _get_graph_provider(request)
        assert exc.value.status_code == 500


# ---------------------------------------------------------------------------
# _get_toolset_metadata
# ---------------------------------------------------------------------------

class TestGetToolsetMetadataValidation:
    def test_valid_toolset(self) -> None:
        from app.api.routes.toolsets import _get_toolset_metadata
        registry = MagicMock()
        registry.get_toolset_metadata.return_value = {
            "display_name": "Jira",
            "isInternal": False,
        }
        result = _get_toolset_metadata(registry, "jira")
        assert result["display_name"] == "Jira"

    def test_empty_type_raises(self) -> None:
        from app.api.routes.toolsets import _get_toolset_metadata
        registry = MagicMock()
        with pytest.raises(HTTPException) as exc:
            _get_toolset_metadata(registry, "")
        assert exc.value.status_code == 400

    def test_whitespace_type_raises(self) -> None:
        from app.api.routes.toolsets import _get_toolset_metadata
        registry = MagicMock()
        with pytest.raises(HTTPException):
            _get_toolset_metadata(registry, "   ")


# ---------------------------------------------------------------------------
# Storage path helpers
# ---------------------------------------------------------------------------

class TestStoragePathAndIdHelpers:
    def test_get_instances_path(self) -> None:
        from app.api.routes.toolsets import _get_instances_path
        path = _get_instances_path("org-1")
        assert path == "/services/toolset-instances"

    def test_get_user_auth_path(self) -> None:
        from app.api.routes.toolsets import _get_user_auth_path
        path = _get_user_auth_path("inst-1", "user-1")
        assert path == "/services/toolsets/inst-1/user-1"

    def test_get_instance_users_prefix(self) -> None:
        from app.api.routes.toolsets import _get_instance_users_prefix
        prefix = _get_instance_users_prefix("inst-1")
        assert prefix == "/services/toolsets/inst-1/"

    def test_get_toolset_oauth_config_path(self) -> None:
        from app.api.routes.toolsets import _get_toolset_oauth_config_path
        path = _get_toolset_oauth_config_path("JIRA")
        assert path == "/services/oauths/toolsets/jira"

    def test_generate_instance_id(self) -> None:
        from app.api.routes.toolsets import _generate_instance_id
        result = _generate_instance_id()
        # Should be a valid UUID string
        uuid.UUID(result)

    def test_generate_oauth_config_id(self) -> None:
        from app.api.routes.toolsets import _generate_oauth_config_id
        result = _generate_oauth_config_id()
        uuid.UUID(result)


# ---------------------------------------------------------------------------
# _apply_tenant_to_microsoft_oauth_url
# ---------------------------------------------------------------------------

class TestApplyTenantToMicrosoftOAuthUrl:
    def test_replaces_tenant(self) -> None:
        from app.api.routes.toolsets import _apply_tenant_to_microsoft_oauth_url
        url = "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"
        result = _apply_tenant_to_microsoft_oauth_url(url, "my-tenant")
        assert "my-tenant" in result
        assert "common" not in result

    def test_no_op_for_empty_tenant(self) -> None:
        from app.api.routes.toolsets import _apply_tenant_to_microsoft_oauth_url
        url = "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"
        result = _apply_tenant_to_microsoft_oauth_url(url, "")
        assert result == url

    def test_no_op_for_none_tenant(self) -> None:
        from app.api.routes.toolsets import _apply_tenant_to_microsoft_oauth_url
        url = "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"
        result = _apply_tenant_to_microsoft_oauth_url(url, None)
        assert result == url

    def test_no_op_for_common_tenant(self) -> None:
        from app.api.routes.toolsets import _apply_tenant_to_microsoft_oauth_url
        url = "https://login.microsoftonline.com/organizations/oauth2/v2.0/token"
        result = _apply_tenant_to_microsoft_oauth_url(url, "common")
        assert result == url

    def test_no_op_for_non_microsoft_url(self) -> None:
        from app.api.routes.toolsets import _apply_tenant_to_microsoft_oauth_url
        url = "https://accounts.google.com/o/oauth2/v2/auth"
        result = _apply_tenant_to_microsoft_oauth_url(url, "my-tenant")
        assert result == url

    def test_no_op_for_empty_url(self) -> None:
        from app.api.routes.toolsets import _apply_tenant_to_microsoft_oauth_url
        result = _apply_tenant_to_microsoft_oauth_url("", "my-tenant")
        assert result == ""

    def test_no_op_for_none_url(self) -> None:
        from app.api.routes.toolsets import _apply_tenant_to_microsoft_oauth_url
        result = _apply_tenant_to_microsoft_oauth_url(None, "my-tenant")
        assert result is None

    def test_token_url(self) -> None:
        from app.api.routes.toolsets import _apply_tenant_to_microsoft_oauth_url
        url = "https://login.microsoftonline.com/common/oauth2/v2.0/token"
        result = _apply_tenant_to_microsoft_oauth_url(url, "abc-123")
        assert "/abc-123/" in result


# ---------------------------------------------------------------------------
# _format_toolset_data
# ---------------------------------------------------------------------------

class TestFormatToolsetDataTools:
    def test_without_tools(self) -> None:
        from app.api.routes.toolsets import _format_toolset_data
        metadata = {
            "display_name": "Jira",
            "description": "Jira integration",
            "category": "project_management",
            "group": "atlassian",
            "icon_path": "/icons/jira.svg",
            "supported_auth_types": ["OAUTH"],
            "tools": [{"name": "search"}, {"name": "create_issue"}],
        }
        result = _format_toolset_data("jira", metadata)
        assert result["name"] == "jira"
        assert result["displayName"] == "Jira"
        assert result["toolCount"] == 2
        assert "tools" not in result

    def test_with_tools(self) -> None:
        from app.api.routes.toolsets import _format_toolset_data
        metadata = {
            "tools": [
                {"name": "search", "description": "Search issues", "parameters": [], "returns": "list", "tags": ["query"]},
            ],
        }
        result = _format_toolset_data("jira", metadata, include_tools=True)
        assert len(result["tools"]) == 1
        assert result["tools"][0]["fullName"] == "jira.search"
        assert result["tools"][0]["displayName"] == "Search"

    def test_empty_metadata(self) -> None:
        from app.api.routes.toolsets import _format_toolset_data
        result = _format_toolset_data("test", {})
        assert result["name"] == "test"
        assert result["toolCount"] == 0


# ---------------------------------------------------------------------------
# _load_toolset_instances
# ---------------------------------------------------------------------------

class TestLoadToolsetInstancesResults:
    @pytest.mark.asyncio
    async def test_keeps_only_the_orgs_instances(self) -> None:
        from app.api.routes.toolsets import _load_toolset_instances
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=[
            {"_id": "1", "orgId": "org-1"},
            {"_id": "2", "orgId": "org-1"},
            {"_id": "3", "orgId": "org-2"},
        ])
        bridge_cas(cs)
        result = await _load_toolset_instances("org-1", cs)
        assert [i["_id"] for i in result] == ["1", "2"]

    @pytest.mark.asyncio
    async def test_empty_returns_empty(self) -> None:
        from app.api.routes.toolsets import _load_toolset_instances
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=[])
        bridge_cas(cs)
        result = await _load_toolset_instances("org-1", cs)
        assert result == []


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

class TestConstants:
    def test_oauth_infrastructure_fields_is_frozenset(self) -> None:
        from app.api.routes.toolsets import OAUTH_INFRASTRUCTURE_FIELDS
        assert isinstance(OAUTH_INFRASTRUCTURE_FIELDS, frozenset)
        assert "redirectUri" in OAUTH_INFRASTRUCTURE_FIELDS
        assert "clientId" not in OAUTH_INFRASTRUCTURE_FIELDS

    def test_default_constants(self) -> None:
        from app.api.routes.toolsets import (
            DEFAULT_TOOLSET_INSTANCES_PATH,
            ENCRYPTED_KEY_PARTS_COUNT,
            MAX_AGENT_NAMES_DISPLAY,
            SPLIT_PATH_EXPECTED_PARTS,
        )
        assert DEFAULT_TOOLSET_INSTANCES_PATH == "/services/toolset-instances"
        assert MAX_AGENT_NAMES_DISPLAY == 3
        assert SPLIT_PATH_EXPECTED_PARTS == 2
        assert ENCRYPTED_KEY_PARTS_COUNT == 2


# ---------------------------------------------------------------------------
# _format_toolset_data — deeper coverage
# ---------------------------------------------------------------------------

class TestFormatToolsetDataDeep:
    """Deeper tests for _format_toolset_data with full metadata, OAuth URLs, tool schemas."""

    def test_all_metadata_fields_present(self) -> None:
        from app.api.routes.toolsets import _format_toolset_data
        metadata = {
            "display_name": "Microsoft Graph",
            "description": "MS Graph integration",
            "category": "productivity",
            "group": "microsoft",
            "icon_path": "/icons/ms-graph.svg",
            "supported_auth_types": ["OAUTH", "API_KEY"],
            "tools": [
                {"name": "get_files", "description": "Get files", "parameters": [{"name": "path", "type": "string"}], "returns": "list", "tags": ["read", "files"]},
                {"name": "send_email", "description": "Send email", "parameters": [{"name": "to"}, {"name": "body"}], "returns": "dict", "tags": ["write", "email"]},
            ],
        }
        result = _format_toolset_data("msgraph", metadata)
        assert result["name"] == "msgraph"
        assert result["displayName"] == "Microsoft Graph"
        assert result["description"] == "MS Graph integration"
        assert result["category"] == "productivity"
        assert result["group"] == "microsoft"
        assert result["iconPath"] == "/icons/ms-graph.svg"
        assert result["supportedAuthTypes"] == ["OAUTH", "API_KEY"]
        assert result["toolCount"] == 2
        assert "tools" not in result

    def test_include_tools_with_full_schema(self) -> None:
        from app.api.routes.toolsets import _format_toolset_data
        metadata = {
            "tools": [
                {
                    "name": "create_issue",
                    "description": "Create a Jira issue",
                    "parameters": [
                        {"name": "project", "type": "string", "required": True},
                        {"name": "summary", "type": "string", "required": True},
                    ],
                    "returns": "dict",
                    "tags": ["write", "issues"],
                },
            ],
        }
        result = _format_toolset_data("jira", metadata, include_tools=True)
        tools = result["tools"]
        assert len(tools) == 1
        tool = tools[0]
        assert tool["name"] == "create_issue"
        assert tool["fullName"] == "jira.create_issue"
        assert tool["displayName"] == "Create Issue"
        assert tool["description"] == "Create a Jira issue"
        assert len(tool["parameters"]) == 2
        assert tool["returns"] == "dict"
        assert tool["tags"] == ["write", "issues"]

    def test_tool_display_name_from_underscored_name(self) -> None:
        from app.api.routes.toolsets import _format_toolset_data
        metadata = {
            "tools": [
                {"name": "get_all_user_files"},
            ],
        }
        result = _format_toolset_data("drive", metadata, include_tools=True)
        assert result["tools"][0]["displayName"] == "Get All User Files"

    def test_tool_missing_optional_fields_defaults(self) -> None:
        from app.api.routes.toolsets import _format_toolset_data
        metadata = {
            "tools": [
                {"name": "list_items"},
            ],
        }
        result = _format_toolset_data("app", metadata, include_tools=True)
        tool = result["tools"][0]
        assert tool["description"] == ""
        assert tool["parameters"] == []
        assert tool["returns"] is None
        assert tool["tags"] == []

    def test_metadata_defaults_for_missing_keys(self) -> None:
        from app.api.routes.toolsets import _format_toolset_data
        result = _format_toolset_data("unknown", {})
        assert result["displayName"] == "unknown"
        assert result["description"] == ""
        assert result["category"] == "app"
        assert result["group"] == ""
        assert result["iconPath"] == ""
        assert result["supportedAuthTypes"] == []
        assert result["toolCount"] == 0

    def test_many_tools_count(self) -> None:
        from app.api.routes.toolsets import _format_toolset_data
        metadata = {
            "tools": [{"name": f"tool_{i}"} for i in range(50)],
        }
        result = _format_toolset_data("big_toolset", metadata)
        assert result["toolCount"] == 50

    def test_include_tools_false_no_tools_key(self) -> None:
        from app.api.routes.toolsets import _format_toolset_data
        metadata = {"tools": [{"name": "a"}]}
        result = _format_toolset_data("x", metadata, include_tools=False)
        assert "tools" not in result
        assert result["toolCount"] == 1


# ---------------------------------------------------------------------------
# _load_toolset_instances — deeper coverage
# ---------------------------------------------------------------------------

class TestLoadToolsetInstancesDeep:
    @pytest.mark.asyncio
    async def test_returns_validated_list(self) -> None:
        from app.api.routes.toolsets import _load_toolset_instances
        cs = AsyncMock()
        items = [
            {"_id": "1", "toolsetType": "jira", "orgId": "org-1"},
            {"_id": "2", "toolsetType": "slack", "orgId": "org-1"},
            {"_id": "3", "toolsetType": "jira", "orgId": "org-1"},
        ]
        cs.get_config = AsyncMock(return_value=items)
        bridge_cas(cs)
        result = await _load_toolset_instances("org-1", cs)
        assert len(result) == 3
        assert result[0]["_id"] == "1"

    @pytest.mark.asyncio
    async def test_default_empty_list(self) -> None:
        from app.api.routes.toolsets import _load_toolset_instances
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=None)
        bridge_cas(cs)
        # None with allow_empty=True returns []
        result = await _load_toolset_instances("org-1", cs)
        assert result == []

    @pytest.mark.asyncio
    async def test_non_list_raises_validation_error(self) -> None:
        from app.api.routes.toolsets import _load_toolset_instances
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value="not a list")
        bridge_cas(cs)
        with pytest.raises(HTTPException) as exc:
            await _load_toolset_instances("org-1", cs)
        assert exc.value.status_code == 400
        assert "must be a list" in exc.value.detail

    @pytest.mark.asyncio
    async def test_http_exception_propagated(self) -> None:
        """HTTPException from _validate_list should propagate, not be wrapped."""
        from app.api.routes.toolsets import _load_toolset_instances
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value={"key": "val"})
        bridge_cas(cs)
        with pytest.raises(HTTPException) as exc:
            await _load_toolset_instances("org-1", cs)
        # Should be the 400 from _validate_list, not wrapped 500
        assert exc.value.status_code == 400


# ---------------------------------------------------------------------------
# _apply_tenant_to_microsoft_oauth_url — deeper edge cases
# ---------------------------------------------------------------------------

class TestApplyTenantToMicrosoftOAuthUrlDeep:
    def test_whitespace_only_tenant(self) -> None:
        from app.api.routes.toolsets import _apply_tenant_to_microsoft_oauth_url
        url = "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"
        result = _apply_tenant_to_microsoft_oauth_url(url, "   ")
        assert result == url

    def test_common_case_insensitive(self) -> None:
        from app.api.routes.toolsets import _apply_tenant_to_microsoft_oauth_url
        url = "https://login.microsoftonline.com/organizations/oauth2/v2.0/authorize"
        result = _apply_tenant_to_microsoft_oauth_url(url, "COMMON")
        assert result == url

    def test_tenant_with_guid_format(self) -> None:
        from app.api.routes.toolsets import _apply_tenant_to_microsoft_oauth_url
        url = "https://login.microsoftonline.com/common/oauth2/v2.0/token"
        tenant = "12345678-1234-1234-1234-123456789abc"
        result = _apply_tenant_to_microsoft_oauth_url(url, tenant)
        assert tenant in result
        assert "common" not in result

    def test_already_has_custom_tenant_replaced(self) -> None:
        from app.api.routes.toolsets import _apply_tenant_to_microsoft_oauth_url
        url = "https://login.microsoftonline.com/old-tenant/oauth2/v2.0/authorize"
        result = _apply_tenant_to_microsoft_oauth_url(url, "new-tenant")
        assert "new-tenant" in result
        assert "old-tenant" not in result

    def test_preserves_path_after_tenant(self) -> None:
        from app.api.routes.toolsets import _apply_tenant_to_microsoft_oauth_url
        url = "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"
        result = _apply_tenant_to_microsoft_oauth_url(url, "my-tenant")
        assert result == "https://login.microsoftonline.com/my-tenant/oauth2/v2.0/authorize"

    def test_token_url_preserves_path(self) -> None:
        from app.api.routes.toolsets import _apply_tenant_to_microsoft_oauth_url
        url = "https://login.microsoftonline.com/common/oauth2/v2.0/token"
        result = _apply_tenant_to_microsoft_oauth_url(url, "my-tenant")
        assert result == "https://login.microsoftonline.com/my-tenant/oauth2/v2.0/token"

    def test_url_with_query_params(self) -> None:
        from app.api.routes.toolsets import _apply_tenant_to_microsoft_oauth_url
        url = "https://login.microsoftonline.com/common/oauth2/v2.0/authorize?response_type=code"
        result = _apply_tenant_to_microsoft_oauth_url(url, "my-tenant")
        assert "my-tenant" in result
        assert "response_type=code" in result

    def test_organizations_tenant_no_op(self) -> None:
        """The regex just replaces the tenant segment; 'organizations' is not treated specially."""
        from app.api.routes.toolsets import _apply_tenant_to_microsoft_oauth_url
        url = "https://login.microsoftonline.com/organizations/oauth2/v2.0/token"
        # "organizations" is not == "common" so it WILL be replaced
        result = _apply_tenant_to_microsoft_oauth_url(url, "my-tenant")
        assert "my-tenant" in result


# ---------------------------------------------------------------------------
# _check_instance_name_conflict
# ---------------------------------------------------------------------------

class TestCheckInstanceNameConflictMatching:
    def test_no_conflict_empty_list(self) -> None:
        from app.api.routes.toolsets import _check_instance_name_conflict
        assert _check_instance_name_conflict([], "My Jira", "org-1", "jira") is False

    def test_conflict_same_name_same_org_same_type(self) -> None:
        from app.api.routes.toolsets import _check_instance_name_conflict
        instances = [
            {"_id": "1", "orgId": "org-1", "toolsetType": "jira", "instanceName": "My Jira"},
        ]
        assert _check_instance_name_conflict(instances, "My Jira", "org-1", "jira") is True

    def test_case_insensitive_conflict(self) -> None:
        from app.api.routes.toolsets import _check_instance_name_conflict
        instances = [
            {"_id": "1", "orgId": "org-1", "toolsetType": "jira", "instanceName": "MY JIRA"},
        ]
        assert _check_instance_name_conflict(instances, "my jira", "org-1", "jira") is True

    def test_no_conflict_different_org(self) -> None:
        from app.api.routes.toolsets import _check_instance_name_conflict
        instances = [
            {"_id": "1", "orgId": "org-2", "toolsetType": "jira", "instanceName": "My Jira"},
        ]
        assert _check_instance_name_conflict(instances, "My Jira", "org-1", "jira") is False

    def test_no_conflict_different_toolset_type(self) -> None:
        from app.api.routes.toolsets import _check_instance_name_conflict
        instances = [
            {"_id": "1", "orgId": "org-1", "toolsetType": "slack", "instanceName": "My Jira"},
        ]
        assert _check_instance_name_conflict(instances, "My Jira", "org-1", "jira") is False

    def test_missing_instance_name_no_conflict(self) -> None:
        from app.api.routes.toolsets import _check_instance_name_conflict
        instances = [
            {"_id": "1", "orgId": "org-1", "toolsetType": "jira"},
        ]
        assert _check_instance_name_conflict(instances, "My Jira", "org-1", "jira") is False


# ---------------------------------------------------------------------------
# _check_oauth_name_conflict
# ---------------------------------------------------------------------------

class TestCheckOAuthNameConflict:
    def test_no_conflict_empty(self) -> None:
        from app.api.routes.toolsets import _check_oauth_name_conflict
        assert _check_oauth_name_conflict([], "Config A", "org-1") is False

    def test_conflict_same_name_same_org(self) -> None:
        from app.api.routes.toolsets import _check_oauth_name_conflict
        configs = [
            {"_id": "1", "orgId": "org-1", "oauthInstanceName": "Config A"},
        ]
        assert _check_oauth_name_conflict(configs, "Config A", "org-1") is True

    def test_case_insensitive(self) -> None:
        from app.api.routes.toolsets import _check_oauth_name_conflict
        configs = [
            {"_id": "1", "orgId": "org-1", "oauthInstanceName": "CONFIG A"},
        ]
        assert _check_oauth_name_conflict(configs, "config a", "org-1") is True

    def test_no_conflict_different_org(self) -> None:
        from app.api.routes.toolsets import _check_oauth_name_conflict
        configs = [
            {"_id": "1", "orgId": "org-2", "oauthInstanceName": "Config A"},
        ]
        assert _check_oauth_name_conflict(configs, "Config A", "org-1") is False

    def test_exclude_id_skips_self(self) -> None:
        from app.api.routes.toolsets import _check_oauth_name_conflict
        configs = [
            {"_id": "1", "orgId": "org-1", "oauthInstanceName": "Config A"},
        ]
        assert _check_oauth_name_conflict(configs, "Config A", "org-1", exclude_id="1") is False


# ---------------------------------------------------------------------------
# _encode_state_with_instance / _decode_state_with_instance
# ---------------------------------------------------------------------------

class TestEncodeDecodeStateWithInstance:
    def test_roundtrip(self) -> None:
        from app.api.routes.toolsets import (
            _decode_state_with_instance,
            _encode_state_with_instance,
        )
        encoded = _encode_state_with_instance("csrf_token_abc", "inst-42", "user-99")
        decoded = _decode_state_with_instance(encoded)
        assert decoded["state"] == "csrf_token_abc"
        assert decoded["instance_id"] == "inst-42"
        assert decoded["user_id"] == "user-99"

    def test_encode_is_base64_url_safe(self) -> None:
        import base64

        from app.api.routes.toolsets import _encode_state_with_instance
        encoded = _encode_state_with_instance("state", "inst", "user")
        # Should be decodable as urlsafe base64
        decoded_bytes = base64.urlsafe_b64decode(encoded.encode())
        assert b"state" in decoded_bytes

    def test_decode_invalid_base64_raises(self) -> None:
        from app.api.routes.toolsets import (
            OAuthConfigError,
            _decode_state_with_instance,
        )
        with pytest.raises(OAuthConfigError):
            _decode_state_with_instance("not!valid!base64!!!")

    def test_decode_valid_base64_but_not_json_raises(self) -> None:
        import base64

        from app.api.routes.toolsets import (
            OAuthConfigError,
            _decode_state_with_instance,
        )
        encoded = base64.urlsafe_b64encode(b"not json").decode()
        with pytest.raises(OAuthConfigError, match="not valid JSON"):
            _decode_state_with_instance(encoded)

    def test_decode_json_missing_fields_raises(self) -> None:
        import base64

        from app.api.routes.toolsets import (
            OAuthConfigError,
            _decode_state_with_instance,
        )
        # Missing user_id
        encoded = base64.urlsafe_b64encode(json.dumps({"state": "s", "instance_id": "i"}).encode()).decode()
        with pytest.raises(OAuthConfigError, match="Missing required fields"):
            _decode_state_with_instance(encoded)

    @pytest.mark.parametrize("value", [
        "state instance_id user_id",  # passed the old `in` check as a substring
        ["state", "instance_id", "user_id"],
        {"state": 1, "instance_id": "i", "user_id": "u"},
        {"state": "s", "instance_id": "i", "user_id": 1},
        {"state": "s", "instance_id": {"owner": "o"}, "user_id": "u"},
    ])
    def test_decode_json_not_a_dict_of_strings_raises(self, value: object) -> None:
        import base64

        from app.api.routes.toolsets import (
            OAuthConfigError,
            _decode_state_with_instance,
        )
        encoded = base64.urlsafe_b64encode(json.dumps(value).encode()).decode()
        with pytest.raises(OAuthConfigError, match="Missing required fields"):
            _decode_state_with_instance(encoded)

    def test_decode_json_missing_state_raises(self) -> None:
        import base64

        from app.api.routes.toolsets import (
            OAuthConfigError,
            _decode_state_with_instance,
        )
        encoded = base64.urlsafe_b64encode(json.dumps({"instance_id": "i", "user_id": "u"}).encode()).decode()
        with pytest.raises(OAuthConfigError, match="Missing required fields"):
            _decode_state_with_instance(encoded)

    def test_decode_json_missing_instance_id_raises(self) -> None:
        import base64

        from app.api.routes.toolsets import (
            OAuthConfigError,
            _decode_state_with_instance,
        )
        encoded = base64.urlsafe_b64encode(json.dumps({"state": "s", "user_id": "u"}).encode()).decode()
        with pytest.raises(OAuthConfigError, match="Missing required fields"):
            _decode_state_with_instance(encoded)


# ---------------------------------------------------------------------------
# _get_oauth_configs_for_type
# ---------------------------------------------------------------------------

class TestGetOAuthConfigsForType:
    @pytest.mark.asyncio
    async def test_returns_list(self) -> None:
        from app.api.routes.toolsets import _get_oauth_configs_for_type
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=[{"_id": "1"}, {"_id": "2"}])
        bridge_cas(cs)
        result = await _get_oauth_configs_for_type("jira", cs)
        assert len(result) == 2

    @pytest.mark.asyncio
    async def test_non_list_returns_empty(self) -> None:
        from app.api.routes.toolsets import _get_oauth_configs_for_type
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value="bad data")
        bridge_cas(cs)
        result = await _get_oauth_configs_for_type("jira", cs)
        assert result == []

    @pytest.mark.asyncio
    async def test_a_store_outage_is_503_and_any_other_failure_raises(self) -> None:
        """Read as [], an outage showed no apps and let a delete answer "not found"."""
        from app.api.routes.toolsets import _get_oauth_configs_for_type
        cs = AsyncMock()
        cs.get_config = AsyncMock(side_effect=ConnectionError("etcd down"))
        with pytest.raises(HTTPException) as caught:
            await _get_oauth_configs_for_type("jira", cs)
        assert caught.value.status_code == 503
        cs.get_config = AsyncMock(side_effect=RuntimeError("a bug"))
        with pytest.raises(RuntimeError):
            await _get_oauth_configs_for_type("jira", cs)

    @pytest.mark.asyncio
    async def test_default_empty_list(self) -> None:
        from app.api.routes.toolsets import _get_oauth_configs_for_type
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=[])
        bridge_cas(cs)
        result = await _get_oauth_configs_for_type("jira", cs)
        assert result == []


# ---------------------------------------------------------------------------
# _get_oauth_config_by_id
# ---------------------------------------------------------------------------

class TestGetOAuthConfigById:
    @pytest.mark.asyncio
    async def test_found(self) -> None:
        from app.api.routes.toolsets import _get_oauth_config_by_id
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=[
            {"_id": "cfg-1", "orgId": "org-1", "config": {"clientId": "x"}},
            {"_id": "cfg-2", "orgId": "org-1", "config": {"clientId": "y"}},
        ])
        bridge_cas(cs)
        result = await _get_oauth_config_by_id("jira", "cfg-2", "org-1", cs)
        assert result["config"]["clientId"] == "y"

    @pytest.mark.asyncio
    async def test_not_found_wrong_id(self) -> None:
        from app.api.routes.toolsets import _get_oauth_config_by_id
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=[
            {"_id": "cfg-1", "orgId": "org-1"},
        ])
        bridge_cas(cs)
        result = await _get_oauth_config_by_id("jira", "cfg-999", "org-1", cs)
        assert result is None

    @pytest.mark.asyncio
    async def test_not_found_wrong_org(self) -> None:
        from app.api.routes.toolsets import _get_oauth_config_by_id
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=[
            {"_id": "cfg-1", "orgId": "org-2"},
        ])
        bridge_cas(cs)
        result = await _get_oauth_config_by_id("jira", "cfg-1", "org-1", cs)
        assert result is None

    @pytest.mark.asyncio
    async def test_empty_list_returns_none(self) -> None:
        from app.api.routes.toolsets import _get_oauth_config_by_id
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=[])
        bridge_cas(cs)
        result = await _get_oauth_config_by_id("jira", "cfg-1", "org-1", cs)
        assert result is None


# ---------------------------------------------------------------------------
# _get_oauth_config_from_registry
# ---------------------------------------------------------------------------

class TestGetOAuthConfigFromRegistry:
    def test_not_found_raises(self) -> None:
        from app.api.routes.toolsets import (
            ToolsetNotFoundError,
            _get_oauth_config_from_registry,
        )
        registry = MagicMock()
        registry.get_toolset_metadata.return_value = None
        with pytest.raises(ToolsetNotFoundError):
            _get_oauth_config_from_registry("missing", registry)

    def test_no_oauth_config_raises(self) -> None:
        from app.api.routes.toolsets import (
            OAuthConfigError,
            _get_oauth_config_from_registry,
        )
        registry = MagicMock()
        registry.get_toolset_metadata.return_value = {
            "config": {},
            "supported_auth_types": ["API_KEY"],
        }
        with pytest.raises(OAuthConfigError, match="does not support OAuth"):
            _get_oauth_config_from_registry("apikey_only", registry)

    def test_incomplete_oauth_config_raises(self) -> None:
        from app.api.routes.toolsets import (
            OAuthConfigError,
            _get_oauth_config_from_registry,
        )
        registry = MagicMock()
        # Has _oauth_configs but the config object is missing attributes
        mock_oauth = MagicMock(spec=[])  # Empty spec = no attributes
        registry.get_toolset_metadata.return_value = {
            "config": {"_oauth_configs": {"OAUTH": mock_oauth}},
        }
        with pytest.raises(OAuthConfigError, match="incomplete OAuth configuration"):
            _get_oauth_config_from_registry("broken", registry)

    def test_valid_returns_oauth_config(self) -> None:
        from app.api.routes.toolsets import _get_oauth_config_from_registry
        registry = MagicMock()
        mock_oauth = MagicMock()
        mock_oauth.authorize_url = "https://auth.example.com/authorize"
        mock_oauth.token_url = "https://auth.example.com/token"
        registry.get_toolset_metadata.return_value = {
            "config": {"_oauth_configs": {"OAUTH": mock_oauth}},
        }
        result = _get_oauth_config_from_registry("toolset", registry)
        assert result is mock_oauth


# ---------------------------------------------------------------------------
# _build_oauth_config
# ---------------------------------------------------------------------------

class TestBuildOAuthConfig:
    @pytest.mark.asyncio
    async def test_missing_client_id_raises(self) -> None:
        from app.api.routes.toolsets import InvalidAuthConfigError, _build_oauth_config
        with pytest.raises(InvalidAuthConfigError, match="Client ID and Client Secret"):
            await _build_oauth_config(
                {"clientId": "", "clientSecret": "secret"}, "jira", MagicMock()
            )

    @pytest.mark.asyncio
    async def test_missing_client_secret_raises(self) -> None:
        from app.api.routes.toolsets import InvalidAuthConfigError, _build_oauth_config
        with pytest.raises(InvalidAuthConfigError, match="Client ID and Client Secret"):
            await _build_oauth_config(
                {"clientId": "id", "clientSecret": ""}, "jira", MagicMock()
            )

    @pytest.mark.asyncio
    async def test_valid_config_returned(self) -> None:
        from app.api.routes.toolsets import _build_oauth_config
        registry = MagicMock()
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = ["read", "write"]
        mock_oauth = MagicMock()
        mock_oauth.authorize_url = "https://auth.example.com/authorize"
        mock_oauth.token_url = "https://auth.example.com/token"
        mock_oauth.redirect_uri = "/callback"
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = None
        mock_oauth.token_access_type = None
        mock_oauth.scope_parameter_name = "scope"
        mock_oauth.token_response_path = None
        registry.get_toolset_metadata.return_value = {
            "config": {"_oauth_configs": {"OAUTH": mock_oauth}},
        }
        result = await _build_oauth_config(
            {"clientId": "my-id", "clientSecret": "my-secret"},
            "test_toolset",
            registry,
            base_url="https://app.example.com",
        )
        assert result["clientId"] == "my-id"
        assert result["clientSecret"] == "my-secret"
        assert result["redirectUri"] == "https://app.example.com//callback"
        assert result["scopes"] == ["read", "write"]
        assert result["name"] == "test_toolset"

    @pytest.mark.asyncio
    async def test_tenant_id_included_in_config(self) -> None:
        from app.api.routes.toolsets import _build_oauth_config
        registry = MagicMock()
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = []
        mock_oauth = MagicMock()
        mock_oauth.authorize_url = "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"
        mock_oauth.token_url = "https://login.microsoftonline.com/common/oauth2/v2.0/token"
        mock_oauth.redirect_uri = "/callback"
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = None
        mock_oauth.token_access_type = None
        mock_oauth.scope_parameter_name = "scope"
        mock_oauth.token_response_path = None
        registry.get_toolset_metadata.return_value = {
            "config": {"_oauth_configs": {"OAUTH": mock_oauth}},
        }
        result = await _build_oauth_config(
            {"clientId": "id", "clientSecret": "secret", "tenantId": "my-tenant"},
            "msgraph",
            registry,
        )
        assert result["tenantId"] == "my-tenant"
        assert "my-tenant" in result["authorizeUrl"]
        assert "my-tenant" in result["tokenUrl"]


# ---------------------------------------------------------------------------
# _create_or_update_toolset_oauth_config
# ---------------------------------------------------------------------------

class TestCreateOrUpdateToolsetOAuthConfig:
    """Tests for _create_or_update_toolset_oauth_config()."""

    @pytest.mark.asyncio
    async def test_create_new_config(self) -> None:
        from app.api.routes.toolsets import _create_or_update_toolset_oauth_config

        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=[])
        bridge_cas(config_service)
        config_service.set_config = AsyncMock()

        registry = MagicMock()
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = ["read"]
        mock_oauth = MagicMock()
        mock_oauth.authorize_url = "https://auth.example.com/authorize"
        mock_oauth.token_url = "https://auth.example.com/token"
        mock_oauth.redirect_uri = "/cb"
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = None
        mock_oauth.token_access_type = None
        mock_oauth.scope_parameter_name = "scope"
        mock_oauth.token_response_path = None
        registry.get_toolset_metadata.return_value = {
            "config": {"_oauth_configs": {"OAUTH": mock_oauth}},
        }

        result_id = await _create_or_update_toolset_oauth_config(
            toolset_type="jira",
            auth_config={"type": "OAUTH", "clientId": "cid", "clientSecret": "cs"},
            instance_name="My Jira",
            user_id="user-1",
            org_id="org-1",
            config_service=config_service,
            registry=registry,
            base_url="https://app.example.com",
        )
        assert result_id is not None
        uuid.UUID(result_id)
        config_service.set_config.assert_awaited_once()
        saved = config_service.set_config.call_args.args[1][0]
        assert saved["createdBy"] == "user-1"
        assert saved["updatedBy"] == "user-1"
        assert saved["userId"] == "user-1"
        assert saved["toolsetType"] == "jira"
        # Toolset OAuth apps have no connector scope.
        assert "connectorScope" not in saved

    @pytest.mark.asyncio
    async def test_update_existing_config(self) -> None:
        from app.api.routes.toolsets import _create_or_update_toolset_oauth_config

        config_service = AsyncMock()
        existing_cfg = {
            "_id": "existing-cfg",
            "orgId": "org-1",
            "config": {"clientId": "old-id"},
            "updatedAtTimestamp": 100,
        }
        config_service.get_config = AsyncMock(return_value=[existing_cfg])
        bridge_cas(config_service)
        config_service.set_config = AsyncMock()

        registry = MagicMock()
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = []
        mock_oauth = MagicMock()
        mock_oauth.authorize_url = "https://auth.example.com/authorize"
        mock_oauth.token_url = "https://auth.example.com/token"
        mock_oauth.redirect_uri = "/cb"
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = None
        mock_oauth.token_access_type = None
        mock_oauth.scope_parameter_name = "scope"
        mock_oauth.token_response_path = None
        registry.get_toolset_metadata.return_value = {
            "config": {"_oauth_configs": {"OAUTH": mock_oauth}},
        }

        result_id = await _create_or_update_toolset_oauth_config(
            toolset_type="jira",
            auth_config={"type": "OAUTH", "clientId": "new-id", "clientSecret": "new-secret"},
            instance_name="Jira",
            user_id="user-1",
            org_id="org-1",
            config_service=config_service,
            registry=registry,
            base_url="https://app.example.com",
            oauth_config_id="existing-cfg",
        )
        assert result_id == "existing-cfg"
        config_service.set_config.assert_awaited_once()
        assert config_service.set_config.call_args.args[1][0]["updatedBy"] == "user-1"

    @pytest.mark.asyncio
    async def test_update_not_found_falls_through_to_create(self) -> None:
        from app.api.routes.toolsets import _create_or_update_toolset_oauth_config

        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=[])
        bridge_cas(config_service)
        config_service.set_config = AsyncMock()

        registry = MagicMock()
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = []
        mock_oauth = MagicMock()
        mock_oauth.authorize_url = "https://auth.example.com/authorize"
        mock_oauth.token_url = "https://auth.example.com/token"
        mock_oauth.redirect_uri = "/cb"
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = None
        mock_oauth.token_access_type = None
        mock_oauth.scope_parameter_name = "scope"
        mock_oauth.token_response_path = None
        registry.get_toolset_metadata.return_value = {
            "config": {"_oauth_configs": {"OAUTH": mock_oauth}},
        }

        result_id = await _create_or_update_toolset_oauth_config(
            toolset_type="jira",
            auth_config={"type": "OAUTH", "clientId": "cid", "clientSecret": "cs"},
            instance_name="Jira",
            user_id="user-1",
            org_id="org-1",
            config_service=config_service,
            registry=registry,
            base_url="https://app.example.com",
            oauth_config_id="nonexistent-cfg",
        )
        # Falls through to create, so ID should be new
        assert result_id is not None
        assert result_id != "nonexistent-cfg"

    @pytest.mark.asyncio
    async def test_exception_raises_500(self) -> None:
        """When set_config fails during creation, it raises the 500 the routes answer."""
        from app.api.routes.toolsets import _create_or_update_toolset_oauth_config

        config_service = AsyncMock()
        # get_config succeeds (returns empty list), but set_config fails
        config_service.get_config = AsyncMock(return_value=[])
        bridge_cas(config_service)
        config_service.set_config = AsyncMock(side_effect=RuntimeError("etcd write failed"))

        registry = MagicMock()
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = []
        mock_oauth = MagicMock()
        mock_oauth.authorize_url = "https://auth.example.com/authorize"
        mock_oauth.token_url = "https://auth.example.com/token"
        mock_oauth.redirect_uri = "/cb"
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = None
        mock_oauth.token_access_type = None
        mock_oauth.scope_parameter_name = "scope"
        mock_oauth.token_response_path = None
        registry.get_toolset_metadata.return_value = {
            "config": {"_oauth_configs": {"OAUTH": mock_oauth}},
        }

        with pytest.raises(HTTPException) as exc:
            await _create_or_update_toolset_oauth_config(
                toolset_type="jira",
                auth_config={"type": "OAUTH", "clientId": "cid", "clientSecret": "cs"},
                instance_name="Jira",
                user_id="user-1",
                org_id="org-1",
                config_service=config_service,
                registry=registry,
                base_url="",
            )
        assert_oauth_app_save_failed(exc)


# ---------------------------------------------------------------------------
# _prepare_toolset_auth_config
# ---------------------------------------------------------------------------

class TestPrepareToolsetAuthConfig:
    """Tests for _prepare_toolset_auth_config()."""

    @pytest.mark.asyncio
    async def test_non_oauth_type_returned_as_is(self) -> None:
        from app.api.routes.toolsets import _prepare_toolset_auth_config

        auth_config = {"type": "API_KEY", "apiKey": "my-key"}
        result = await _prepare_toolset_auth_config(
            auth_config, "jira", MagicMock(), AsyncMock()
        )
        assert result == auth_config

    @pytest.mark.asyncio
    async def test_oauth_type_enriched(self) -> None:
        from app.api.routes.toolsets import _prepare_toolset_auth_config

        registry = MagicMock()
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = ["read", "write"]
        mock_oauth = MagicMock()
        mock_oauth.authorize_url = "https://auth.example.com/authorize"
        mock_oauth.token_url = "https://auth.example.com/token"
        mock_oauth.redirect_uri = "/callback"
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = None
        mock_oauth.token_access_type = None
        mock_oauth.scope_parameter_name = "scope"
        mock_oauth.token_response_path = None
        registry.get_toolset_metadata.return_value = {
            "config": {"_oauth_configs": {"OAUTH": mock_oauth}},
        }

        config_service = AsyncMock()
        auth_config = {"type": "OAUTH", "clientId": "cid"}
        result = await _prepare_toolset_auth_config(
            auth_config, "jira", registry, config_service, "https://app.example.com"
        )
        assert result["authorizeUrl"] == "https://auth.example.com/authorize"
        assert result["tokenUrl"] == "https://auth.example.com/token"
        assert result["scopes"] == ["read", "write"]
        assert "callback" in result["redirectUri"]

    @pytest.mark.asyncio
    async def test_oauth_with_tenant_substitution(self) -> None:
        from app.api.routes.toolsets import _prepare_toolset_auth_config

        registry = MagicMock()
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = []
        mock_oauth = MagicMock()
        mock_oauth.authorize_url = "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"
        mock_oauth.token_url = "https://login.microsoftonline.com/common/oauth2/v2.0/token"
        mock_oauth.redirect_uri = "/cb"
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = None
        mock_oauth.token_access_type = None
        mock_oauth.scope_parameter_name = "scope"
        mock_oauth.token_response_path = None
        registry.get_toolset_metadata.return_value = {
            "config": {"_oauth_configs": {"OAUTH": mock_oauth}},
        }

        config_service = AsyncMock()
        auth_config = {"type": "OAUTH", "tenantId": "my-tenant"}
        result = await _prepare_toolset_auth_config(
            auth_config, "msgraph", registry, config_service, "https://app.example.com"
        )
        assert "my-tenant" in result["authorizeUrl"]
        assert "my-tenant" in result["tokenUrl"]

    @pytest.mark.asyncio
    async def test_oauth_fallback_base_url_from_endpoints(self) -> None:
        from app.api.routes.toolsets import _prepare_toolset_auth_config

        registry = MagicMock()
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = []
        mock_oauth = MagicMock()
        mock_oauth.authorize_url = "https://auth.example.com/authorize"
        mock_oauth.token_url = "https://auth.example.com/token"
        mock_oauth.redirect_uri = "/callback"
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = None
        mock_oauth.token_access_type = None
        mock_oauth.scope_parameter_name = "scope"
        mock_oauth.token_response_path = None
        registry.get_toolset_metadata.return_value = {
            "config": {"_oauth_configs": {"OAUTH": mock_oauth}},
        }

        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value={
            "frontend": {"publicEndpoint": "https://frontend.example.com"}
        })
        bridge_cas(config_service)

        auth_config = {"type": "OAUTH"}
        result = await _prepare_toolset_auth_config(
            auth_config, "jira", registry, config_service, base_url=None
        )
        assert "frontend.example.com" in result["redirectUri"]


# ---------------------------------------------------------------------------
# _deauth_all_instance_users
# ---------------------------------------------------------------------------

class TestDeauthAllInstanceUsersCounts:
    """Tests for _deauth_all_instance_users()."""

    @pytest.mark.asyncio
    async def test_no_users_returns_zero(self) -> None:
        from app.api.routes.toolsets import _deauth_all_instance_users

        config_service = AsyncMock()
        config_service.list_keys_in_directory = AsyncMock(return_value=[])
        count = await _deauth_all_instance_users("inst-1", config_service)
        assert count == 0

    @pytest.mark.asyncio
    async def test_deauths_users(self) -> None:
        from app.api.routes.toolsets import _deauth_all_instance_users

        config_service = AsyncMock()
        config_service.list_keys_in_directory = AsyncMock(
            return_value=["/services/toolsets/inst-1/user-1", "/services/toolsets/inst-1/user-2"]
        )
        config_service.get_config = AsyncMock(return_value={"isAuthenticated": True})
        bridge_cas(config_service)
        config_service.set_config = AsyncMock()

        count = await _deauth_all_instance_users("inst-1", config_service)
        assert count == 2
        # Verify set_config was called with isAuthenticated=False
        for call_args in config_service.set_config.call_args_list:
            auth_data = call_args[0][1]
            assert auth_data["isAuthenticated"] is False
            assert auth_data["deauthReason"] == "admin_oauth_config_updated"

    @pytest.mark.asyncio
    async def test_list_keys_error_returns_zero(self) -> None:
        from app.api.routes.toolsets import _deauth_all_instance_users

        config_service = AsyncMock()
        config_service.list_keys_in_directory = AsyncMock(side_effect=RuntimeError("etcd down"))
        count = await _deauth_all_instance_users("inst-1", config_service)
        assert count == 0

    @pytest.mark.asyncio
    async def test_individual_deauth_failure_still_counts(self) -> None:
        from app.api.routes.toolsets import _deauth_all_instance_users

        config_service = AsyncMock()
        config_service.list_keys_in_directory = AsyncMock(
            return_value=["/services/toolsets/inst-1/user-1"]
        )
        # get_config returns None for this user
        config_service.get_config = AsyncMock(return_value=None)
        bridge_cas(config_service)

        count = await _deauth_all_instance_users("inst-1", config_service)
        # Still counts since list_keys returned 1
        assert count == 1


# ---------------------------------------------------------------------------
# _deauth_all_instance_users — deeper edge cases
# ---------------------------------------------------------------------------

class TestDeauthAllInstanceUsersDeep:
    @pytest.mark.asyncio
    async def test_deauth_skips_non_dict_records(self) -> None:
        """Records that are not dicts are skipped gracefully."""
        from app.api.routes.toolsets import _deauth_all_instance_users

        config_service = AsyncMock()
        config_service.list_keys_in_directory = AsyncMock(
            return_value=["/services/toolsets/inst-1/user-1"]
        )
        # get_config returns a string, not a dict
        config_service.get_config = AsyncMock(return_value="not a dict")
        bridge_cas(config_service)

        count = await _deauth_all_instance_users("inst-1", config_service)
        assert count == 1
        # set_config should not be called since record is not a dict
        config_service.set_config.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_deauth_handles_set_config_failure(self) -> None:
        """Individual set_config failures don't prevent counting."""
        from app.api.routes.toolsets import _deauth_all_instance_users

        config_service = AsyncMock()
        config_service.list_keys_in_directory = AsyncMock(
            return_value=[
                "/services/toolsets/inst-1/user-1",
                "/services/toolsets/inst-1/user-2",
            ]
        )
        config_service.get_config = AsyncMock(return_value={"isAuthenticated": True})
        bridge_cas(config_service)
        config_service.set_config = AsyncMock(side_effect=RuntimeError("write fail"))

        count = await _deauth_all_instance_users("inst-1", config_service)
        assert count == 2

    @pytest.mark.asyncio
    async def test_deauth_sets_deauth_timestamp(self) -> None:
        """Deauth sets deauthAt timestamp field."""
        from app.api.routes.toolsets import _deauth_all_instance_users

        config_service = AsyncMock()
        config_service.list_keys_in_directory = AsyncMock(
            return_value=["/services/toolsets/inst-1/user-1"]
        )
        config_service.get_config = AsyncMock(return_value={"isAuthenticated": True})
        bridge_cas(config_service)
        config_service.set_config = AsyncMock()

        await _deauth_all_instance_users("inst-1", config_service)
        call_args = config_service.set_config.call_args[0][1]
        assert "deauthAt" in call_args
        assert isinstance(call_args["deauthAt"], int)


# ---------------------------------------------------------------------------
# _prepare_toolset_auth_config — additional params and token access type
# ---------------------------------------------------------------------------

class TestPrepareToolsetAuthConfigDeep:
    @pytest.mark.asyncio
    async def test_additional_params_included(self) -> None:
        from app.api.routes.toolsets import _prepare_toolset_auth_config

        registry = MagicMock()
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = []
        mock_oauth = MagicMock()
        mock_oauth.authorize_url = "https://auth.example.com/authorize"
        mock_oauth.token_url = "https://auth.example.com/token"
        mock_oauth.redirect_uri = "/callback"
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = {"prompt": "consent"}
        mock_oauth.token_access_type = "offline"
        mock_oauth.scope_parameter_name = "custom_scope"
        mock_oauth.token_response_path = "data.access_token"
        registry.get_toolset_metadata.return_value = {
            "config": {"_oauth_configs": {"OAUTH": mock_oauth}},
        }

        config_service = AsyncMock()
        auth_config = {"type": "OAUTH", "clientId": "cid"}
        result = await _prepare_toolset_auth_config(
            auth_config, "jira", registry, config_service, "https://app.example.com"
        )
        assert result["additionalParams"] == {"prompt": "consent"}
        assert result["tokenAccessType"] == "offline"
        assert result["scopeParameterName"] == "custom_scope"
        assert result["tokenResponsePath"] == "data.access_token"

    @pytest.mark.asyncio
    async def test_no_additional_params_when_absent(self) -> None:
        from app.api.routes.toolsets import _prepare_toolset_auth_config

        registry = MagicMock()
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = []
        mock_oauth = MagicMock()
        mock_oauth.authorize_url = "https://auth.example.com/authorize"
        mock_oauth.token_url = "https://auth.example.com/token"
        mock_oauth.redirect_uri = "/callback"
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = None
        mock_oauth.token_access_type = None
        mock_oauth.scope_parameter_name = "scope"
        mock_oauth.token_response_path = None
        registry.get_toolset_metadata.return_value = {
            "config": {"_oauth_configs": {"OAUTH": mock_oauth}},
        }

        config_service = AsyncMock()
        auth_config = {"type": "OAUTH"}
        result = await _prepare_toolset_auth_config(
            auth_config, "jira", registry, config_service, "https://app.example.com"
        )
        assert "additionalParams" not in result
        assert "tokenAccessType" not in result
        assert "scopeParameterName" not in result
        assert "tokenResponsePath" not in result

    @pytest.mark.asyncio
    async def test_fallback_redirect_uri_when_config_endpoint_fails(self) -> None:
        from app.api.routes.toolsets import _prepare_toolset_auth_config

        registry = MagicMock()
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = []
        mock_oauth = MagicMock()
        mock_oauth.authorize_url = "https://auth.example.com/authorize"
        mock_oauth.token_url = "https://auth.example.com/token"
        mock_oauth.redirect_uri = "/callback"
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = None
        mock_oauth.token_access_type = None
        mock_oauth.scope_parameter_name = "scope"
        mock_oauth.token_response_path = None
        registry.get_toolset_metadata.return_value = {
            "config": {"_oauth_configs": {"OAUTH": mock_oauth}},
        }

        config_service = AsyncMock()
        config_service.get_config = AsyncMock(side_effect=RuntimeError("etcd down"))
        bridge_cas(config_service)

        auth_config = {"type": "OAUTH"}
        result = await _prepare_toolset_auth_config(
            auth_config, "jira", registry, config_service, base_url=None
        )
        # Should fall back to localhost
        assert "localhost" in result["redirectUri"]
        assert "callback" in result["redirectUri"]


# ---------------------------------------------------------------------------
# _build_oauth_config — deeper coverage
# ---------------------------------------------------------------------------

class TestBuildOAuthConfigDeep:
    @pytest.mark.asyncio
    async def test_custom_redirect_uri_preserved(self) -> None:
        from app.api.routes.toolsets import _build_oauth_config

        registry = MagicMock()
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = []
        mock_oauth = MagicMock()
        mock_oauth.authorize_url = "https://auth.example.com/authorize"
        mock_oauth.token_url = "https://auth.example.com/token"
        mock_oauth.redirect_uri = "/callback"
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = None
        mock_oauth.token_access_type = None
        mock_oauth.scope_parameter_name = "scope"
        mock_oauth.token_response_path = None
        registry.get_toolset_metadata.return_value = {
            "config": {"_oauth_configs": {"OAUTH": mock_oauth}},
        }

        result = await _build_oauth_config(
            {
                "clientId": "id",
                "clientSecret": "secret",
                "redirectUri": "https://custom.example.com/callback",
            },
            "toolset",
            registry,
        )
        assert result["redirectUri"] == "https://custom.example.com/callback"

    @pytest.mark.asyncio
    async def test_custom_scopes_preserved(self) -> None:
        from app.api.routes.toolsets import _build_oauth_config

        registry = MagicMock()
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = ["default"]
        mock_oauth = MagicMock()
        mock_oauth.authorize_url = "https://auth.example.com/authorize"
        mock_oauth.token_url = "https://auth.example.com/token"
        mock_oauth.redirect_uri = "/callback"
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = None
        mock_oauth.token_access_type = None
        mock_oauth.scope_parameter_name = "scope"
        mock_oauth.token_response_path = None
        registry.get_toolset_metadata.return_value = {
            "config": {"_oauth_configs": {"OAUTH": mock_oauth}},
        }

        result = await _build_oauth_config(
            {
                "clientId": "id",
                "clientSecret": "secret",
                "scopes": ["custom_read", "custom_write"],
            },
            "toolset",
            registry,
        )
        assert result["scopes"] == ["custom_read", "custom_write"]

    @pytest.mark.asyncio
    async def test_additional_params_from_auth_config(self) -> None:
        from app.api.routes.toolsets import _build_oauth_config

        registry = MagicMock()
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = []
        mock_oauth = MagicMock()
        mock_oauth.authorize_url = "https://auth.example.com/authorize"
        mock_oauth.token_url = "https://auth.example.com/token"
        mock_oauth.redirect_uri = "/callback"
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = {"from_registry": True}
        mock_oauth.token_access_type = None
        mock_oauth.scope_parameter_name = "scope"
        mock_oauth.token_response_path = None
        registry.get_toolset_metadata.return_value = {
            "config": {"_oauth_configs": {"OAUTH": mock_oauth}},
        }

        result = await _build_oauth_config(
            {
                "clientId": "id",
                "clientSecret": "secret",
                "additionalParams": {"from_user": True},
            },
            "toolset",
            registry,
        )
        # User-supplied additionalParams should take precedence
        assert result["additionalParams"] == {"from_user": True}

    @pytest.mark.asyncio
    async def test_token_access_type_from_registry(self) -> None:
        from app.api.routes.toolsets import _build_oauth_config

        registry = MagicMock()
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = []
        mock_oauth = MagicMock()
        mock_oauth.authorize_url = "https://auth.example.com/authorize"
        mock_oauth.token_url = "https://auth.example.com/token"
        mock_oauth.redirect_uri = "/callback"
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = None
        mock_oauth.token_access_type = "offline"
        mock_oauth.scope_parameter_name = "scope"
        mock_oauth.token_response_path = None
        registry.get_toolset_metadata.return_value = {
            "config": {"_oauth_configs": {"OAUTH": mock_oauth}},
        }

        result = await _build_oauth_config(
            {"clientId": "id", "clientSecret": "secret"},
            "toolset",
            registry,
        )
        assert result["tokenAccessType"] == "offline"

    @pytest.mark.asyncio
    async def test_scope_parameter_name_from_registry(self) -> None:
        from app.api.routes.toolsets import _build_oauth_config

        registry = MagicMock()
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = []
        mock_oauth = MagicMock()
        mock_oauth.authorize_url = "https://auth.example.com/authorize"
        mock_oauth.token_url = "https://auth.example.com/token"
        mock_oauth.redirect_uri = "/callback"
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = None
        mock_oauth.token_access_type = None
        mock_oauth.scope_parameter_name = "scp"
        mock_oauth.token_response_path = "nested.token"
        registry.get_toolset_metadata.return_value = {
            "config": {"_oauth_configs": {"OAUTH": mock_oauth}},
        }

        result = await _build_oauth_config(
            {"clientId": "id", "clientSecret": "secret"},
            "toolset",
            registry,
        )
        assert result["scopeParameterName"] == "scp"
        assert result["tokenResponsePath"] == "nested.token"

    @pytest.mark.asyncio
    async def test_no_base_url_falls_back_to_localhost(self) -> None:
        from app.api.routes.toolsets import _build_oauth_config

        registry = MagicMock()
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = []
        mock_oauth = MagicMock()
        mock_oauth.authorize_url = "https://auth.example.com/authorize"
        mock_oauth.token_url = "https://auth.example.com/token"
        mock_oauth.redirect_uri = "/callback"
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = None
        mock_oauth.token_access_type = None
        mock_oauth.scope_parameter_name = "scope"
        mock_oauth.token_response_path = None
        registry.get_toolset_metadata.return_value = {
            "config": {"_oauth_configs": {"OAUTH": mock_oauth}},
        }

        result = await _build_oauth_config(
            {"clientId": "id", "clientSecret": "secret"},
            "toolset",
            registry,
            base_url=None,
        )
        assert "localhost:3001" in result["redirectUri"]


# ---------------------------------------------------------------------------
# _create_or_update_toolset_oauth_config — deep update scenarios
# ---------------------------------------------------------------------------

class TestCreateOrUpdateToolsetOAuthConfigDeep:
    @pytest.mark.asyncio
    async def test_update_preserves_existing_client_secret_when_empty(self) -> None:
        from app.api.routes.toolsets import _create_or_update_toolset_oauth_config

        config_service = AsyncMock()
        existing_cfg = {
            "_id": "cfg-1",
            "orgId": "org-1",
            "config": {"clientId": "old-id", "clientSecret": "old-secret"},
            "updatedAtTimestamp": 100,
        }
        config_service.get_config = AsyncMock(return_value=[existing_cfg])
        bridge_cas(config_service)
        config_service.set_config = AsyncMock()

        registry = MagicMock()
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = []
        mock_oauth = MagicMock()
        mock_oauth.authorize_url = "https://auth.example.com/authorize"
        mock_oauth.token_url = "https://auth.example.com/token"
        mock_oauth.redirect_uri = "/cb"
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = None
        mock_oauth.token_access_type = None
        mock_oauth.scope_parameter_name = "scope"
        mock_oauth.token_response_path = None
        registry.get_toolset_metadata.return_value = {
            "config": {"_oauth_configs": {"OAUTH": mock_oauth}},
        }

        result_id = await _create_or_update_toolset_oauth_config(
            toolset_type="jira",
            auth_config={"type": "OAUTH", "clientId": "new-id", "clientSecret": ""},
            instance_name="Jira",
            user_id="user-1",
            org_id="org-1",
            config_service=config_service,
            registry=registry,
            base_url="https://app.example.com",
            oauth_config_id="cfg-1",
        )
        assert result_id == "cfg-1"
        # The saved config should have the new clientId but preserved clientSecret
        saved_data = config_service.set_config.call_args[0][1]
        assert saved_data[0]["config"]["clientId"] == "new-id"
        assert saved_data[0]["config"]["clientSecret"] == "old-secret"

    @pytest.mark.asyncio
    async def test_update_wrong_org_falls_through_to_create(self) -> None:
        from app.api.routes.toolsets import _create_or_update_toolset_oauth_config

        config_service = AsyncMock()
        existing_cfg = {
            "_id": "cfg-1",
            "orgId": "org-2",  # Different org
            "config": {"clientId": "old-id"},
        }
        config_service.get_config = AsyncMock(return_value=[existing_cfg])
        bridge_cas(config_service)
        config_service.set_config = AsyncMock()

        registry = MagicMock()
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = []
        mock_oauth = MagicMock()
        mock_oauth.authorize_url = "https://auth.example.com/authorize"
        mock_oauth.token_url = "https://auth.example.com/token"
        mock_oauth.redirect_uri = "/cb"
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = None
        mock_oauth.token_access_type = None
        mock_oauth.scope_parameter_name = "scope"
        mock_oauth.token_response_path = None
        registry.get_toolset_metadata.return_value = {
            "config": {"_oauth_configs": {"OAUTH": mock_oauth}},
        }

        result_id = await _create_or_update_toolset_oauth_config(
            toolset_type="jira",
            auth_config={"type": "OAUTH", "clientId": "cid", "clientSecret": "cs"},
            instance_name="Jira",
            user_id="user-1",
            org_id="org-1",
            config_service=config_service,
            registry=registry,
            base_url="https://app.example.com",
            oauth_config_id="cfg-1",
        )
        # Should fall through to create since org doesn't match
        assert result_id is not None
        assert result_id != "cfg-1"


# ---------------------------------------------------------------------------
# _validate_non_empty_string — deeper edge cases
# ---------------------------------------------------------------------------

class TestValidateNonEmptyStringDeep:
    def test_unicode_string_accepted(self) -> None:
        from app.api.routes.toolsets import _validate_non_empty_string
        result = _validate_non_empty_string("  unicode  ", "field")
        assert result == "unicode"

    def test_tab_whitespace_raises(self) -> None:
        from app.api.routes.toolsets import _validate_non_empty_string
        with pytest.raises(HTTPException):
            _validate_non_empty_string("\t\n", "field")

    def test_error_detail_contains_field_name(self) -> None:
        from app.api.routes.toolsets import _validate_non_empty_string
        with pytest.raises(HTTPException) as exc:
            _validate_non_empty_string("", "myField")
        assert "myField" in exc.value.detail

    def test_list_raises(self) -> None:
        from app.api.routes.toolsets import _validate_non_empty_string
        with pytest.raises(HTTPException):
            _validate_non_empty_string(["a"], "field")

    def test_dict_raises(self) -> None:
        from app.api.routes.toolsets import _validate_non_empty_string
        with pytest.raises(HTTPException):
            _validate_non_empty_string({"a": 1}, "field")

    def test_bool_raises(self) -> None:
        from app.api.routes.toolsets import _validate_non_empty_string
        with pytest.raises(HTTPException):
            _validate_non_empty_string(True, "field")


# ---------------------------------------------------------------------------
# _validate_list — deeper edge cases
# ---------------------------------------------------------------------------

class TestValidateListDeep:
    def test_tuple_raises(self) -> None:
        from app.api.routes.toolsets import _validate_list
        with pytest.raises(HTTPException) as exc:
            _validate_list((1, 2, 3), "items")
        assert "must be a list" in exc.value.detail

    def test_nested_list_allowed(self) -> None:
        from app.api.routes.toolsets import _validate_list
        result = _validate_list([[1], [2]], "items")
        assert result == [[1], [2]]

    def test_error_detail_contains_field_name(self) -> None:
        from app.api.routes.toolsets import _validate_list
        with pytest.raises(HTTPException) as exc:
            _validate_list(None, "myItems", allow_empty=False)
        assert "myItems" in exc.value.detail


# ---------------------------------------------------------------------------
# _validate_dict — deeper edge cases
# ---------------------------------------------------------------------------

class TestValidateDictDeep:
    def test_nested_dict_allowed(self) -> None:
        from app.api.routes.toolsets import _validate_dict
        result = _validate_dict({"a": {"b": 1}}, "config")
        assert result == {"a": {"b": 1}}

    def test_error_detail_contains_field_name(self) -> None:
        from app.api.routes.toolsets import _validate_dict
        with pytest.raises(HTTPException) as exc:
            _validate_dict(None, "myConfig", allow_empty=False)
        assert "myConfig" in exc.value.detail

    def test_bool_raises(self) -> None:
        from app.api.routes.toolsets import _validate_dict
        with pytest.raises(HTTPException):
            _validate_dict(True, "config")

    def test_int_raises(self) -> None:
        from app.api.routes.toolsets import _validate_dict
        with pytest.raises(HTTPException):
            _validate_dict(42, "config")


# ---------------------------------------------------------------------------
# _get_user_context — deeper coverage
# ---------------------------------------------------------------------------

class TestGetUserContextDeep:
    def test_state_user_takes_precedence_over_headers(self) -> None:
        from app.api.routes.toolsets import _get_user_context
        request = MagicMock()
        request.state.user = {"userId": "state-user", "orgId": "state-org"}
        request.headers = {"X-User-Id": "header-user", "X-Organization-Id": "header-org"}
        ctx = _get_user_context(request)
        assert ctx["user_id"] == "state-user"
        assert ctx["org_id"] == "state-org"

    def test_missing_org_id_raises(self) -> None:
        from app.api.routes.toolsets import _get_user_context
        request = MagicMock()
        request.state.user = {"userId": "u1"}
        request.headers = {}
        with pytest.raises(HTTPException) as exc:
            _get_user_context(request)
        assert exc.value.status_code == 401

    def test_headers_are_ignored(self) -> None:
        from app.api.routes.toolsets import _get_user_context
        request = MagicMock()
        request.state.user = {}
        request.headers = {"X-User-Id": "header-user", "X-Organization-Id": "header-org"}
        with pytest.raises(HTTPException) as exc:
            _get_user_context(request)
        assert exc.value.status_code == 401


# ===========================================================================
# Route handler tests — Registry endpoints
# ===========================================================================


class TestGetToolsetRegistryEndpoint:
    @pytest.mark.asyncio
    async def test_basic_listing(self) -> None:
        from app.api.routes.toolsets import get_toolset_registry_endpoint

        registry = MagicMock()
        registry.list_toolsets.return_value = ["jira", "slack"]
        registry.get_toolset_metadata.side_effect = lambda name: {
            "name": name,
            "display_name": name.title(),
            "description": f"{name} integration",
            "category": "app",
            "group": "",
            "icon_path": "",
            "supported_auth_types": ["OAUTH"],
            "tools": [{"name": "search"}],
        }

        request = MagicMock()
        request.app.state.toolset_registry = registry

        result = await get_toolset_registry_endpoint(request, page=1, limit=20, search=None, include_tools=True, include_tool_count=True, group_by_category=True)
        assert result["status"] == "success"
        assert len(result["toolsets"]) == 2

    @pytest.mark.asyncio
    async def test_search_filter(self) -> None:
        from app.api.routes.toolsets import get_toolset_registry_endpoint

        registry = MagicMock()
        registry.list_toolsets.return_value = ["jira", "slack"]
        registry.get_toolset_metadata.side_effect = lambda name: {
            "name": name,
            "display_name": name.title(),
            "description": f"{name} integration",
            "category": "app",
            "group": "",
            "icon_path": "",
            "supported_auth_types": [],
            "tools": [],
        }

        request = MagicMock()
        request.app.state.toolset_registry = registry

        result = await get_toolset_registry_endpoint(request, page=1, limit=20, search="jira", include_tools=True, include_tool_count=True, group_by_category=False)
        toolset_names = [t["name"] for t in result["toolsets"]]
        assert "jira" in toolset_names
        assert "slack" not in toolset_names

    @pytest.mark.asyncio
    async def test_internal_toolsets_excluded(self) -> None:
        from app.api.routes.toolsets import get_toolset_registry_endpoint

        registry = MagicMock()
        registry.list_toolsets.return_value = ["jira", "internal_tool"]

        def mock_meta(name):
            if name == "internal_tool":
                return {"isInternal": True, "name": name, "tools": []}
            return {
                "name": name, "display_name": name.title(), "description": "",
                "category": "app", "tools": [],
            }

        registry.get_toolset_metadata.side_effect = mock_meta

        request = MagicMock()
        request.app.state.toolset_registry = registry

        result = await get_toolset_registry_endpoint(request, page=1, limit=20, search=None, include_tools=True, include_tool_count=True, group_by_category=False)
        names = [t["name"] for t in result["toolsets"]]
        assert "internal_tool" not in names

    @pytest.mark.asyncio
    async def test_group_by_category(self) -> None:
        from app.api.routes.toolsets import get_toolset_registry_endpoint

        registry = MagicMock()
        registry.list_toolsets.return_value = ["jira"]
        registry.get_toolset_metadata.return_value = {
            "name": "jira", "display_name": "Jira", "description": "",
            "category": "project_management", "tools": [],
        }

        request = MagicMock()
        request.app.state.toolset_registry = registry

        result = await get_toolset_registry_endpoint(request, page=1, limit=20, search=None, include_tools=True, include_tool_count=True, group_by_category=True)
        assert "project_management" in result["categorizedToolsets"]


class TestGetToolsetSchema:
    @pytest.mark.asyncio
    async def test_success(self) -> None:
        from app.api.routes.toolsets import get_toolset_schema

        registry = MagicMock()
        registry.get_toolset_metadata.return_value = {
            "name": "jira", "display_name": "Jira", "description": "Jira integration",
            "category": "pm", "supported_auth_types": ["OAUTH"], "tools": [],
        }

        request = MagicMock()
        request.app.state.toolset_registry = registry
        request.app.state.oauth_config_registry = None

        result = await get_toolset_schema("jira", request)
        assert result["status"] == "success"
        assert result["toolset"]["name"] == "jira"

    @pytest.mark.asyncio
    async def test_with_oauth_registry(self) -> None:
        from app.api.routes.toolsets import get_toolset_schema

        registry = MagicMock()
        registry.get_toolset_metadata.return_value = {
            "name": "jira", "display_name": "Jira", "description": "",
            "category": "pm", "supported_auth_types": ["OAUTH"], "tools": [],
        }

        oauth_registry = MagicMock()
        oauth_registry.has_config.return_value = True
        oauth_registry.get_metadata.return_value = {"type": "OAUTH"}

        request = MagicMock()
        request.app.state.toolset_registry = registry
        request.app.state.oauth_config_registry = oauth_registry

        result = await get_toolset_schema("jira", request)
        assert result["toolset"]["oauthConfig"] == {"type": "OAUTH"}


class TestGetAllTools:
    @pytest.mark.asyncio
    async def test_returns_flat_list(self) -> None:
        from app.api.routes.toolsets import get_all_tools

        registry = MagicMock()
        registry.list_toolsets.return_value = ["jira"]
        registry.get_toolset_metadata.return_value = {
            "name": "jira", "tools": [
                {"name": "search", "description": "Search issues", "parameters": [], "tags": ["query"]},
            ],
        }

        request = MagicMock()
        request.app.state.toolset_registry = registry

        result = await get_all_tools(request, app_name=None, tag=None, search=None)
        assert len(result) == 1
        assert result[0]["full_name"] == "jira.search"

    @pytest.mark.asyncio
    async def test_filter_by_app_name(self) -> None:
        from app.api.routes.toolsets import get_all_tools

        registry = MagicMock()
        registry.list_toolsets.return_value = ["jira", "slack"]

        def mock_meta(name):
            return {"name": name, "tools": [{"name": "action", "description": ""}]}

        registry.get_toolset_metadata.side_effect = mock_meta

        request = MagicMock()
        request.app.state.toolset_registry = registry

        result = await get_all_tools(request, app_name="jira", tag=None, search=None)
        assert all(t["app_name"] == "jira" for t in result)

    @pytest.mark.asyncio
    async def test_filter_by_search(self) -> None:
        from app.api.routes.toolsets import get_all_tools

        registry = MagicMock()
        registry.list_toolsets.return_value = ["jira"]
        registry.get_toolset_metadata.return_value = {
            "name": "jira", "tools": [
                {"name": "search", "description": "Search issues"},
                {"name": "create", "description": "Create issue"},
            ],
        }

        request = MagicMock()
        request.app.state.toolset_registry = registry

        result = await get_all_tools(request, app_name=None, tag=None, search="search")
        assert len(result) == 1
        assert result[0]["tool_name"] == "search"


class TestGetToolsetTools:
    @pytest.mark.asyncio
    async def test_success(self) -> None:
        from app.api.routes.toolsets import get_toolset_tools

        registry = MagicMock()
        registry.get_toolset_metadata.return_value = {
            "name": "jira", "display_name": "Jira",
            "tools": [{"name": "search", "description": "Search"}],
        }

        request = MagicMock()
        request.app.state.toolset_registry = registry

        result = await get_toolset_tools("jira", request)
        assert result["status"] == "success"
        assert len(result["tools"]) == 1
        assert result["tools"][0]["fullName"] == "jira.search"


# ===========================================================================
# Route handler tests — Instance CRUD
# ===========================================================================


class TestCreateToolsetInstance:
    @pytest.mark.asyncio
    async def test_unconfirmed_role_creates_nothing(self) -> None:
        """Read as "member", an administrator's new instance would become personal for good."""
        from app.api.middlewares.caller_role import CallerRole, CallerRoleStatus
        from app.api.routes.toolsets import create_toolset_instance

        request = _make_request(body_dict={"instanceName": "x", "toolsetType": "jira", "authType": "NONE"})
        request.app.state.toolset_registry = _make_registry("jira")
        config_service = AsyncMock()

        with patch("app.api.routes.toolset_resolvers.fetch_caller_role", new_callable=AsyncMock,
                   return_value=CallerRole(CallerRoleStatus.UNKNOWN)):

            with pytest.raises(HTTPException) as exc:
                await create_toolset_instance(request, config_service=config_service)
            assert exc.value.status_code == 503
        config_service.set_config.assert_not_called()


class TestGetToolsetInstances:
    @pytest.mark.asyncio
    async def test_success(self) -> None:
        from app.api.routes.toolsets import get_toolset_instances

        request = MagicMock()
        registry = MagicMock()
        registry.get_toolset_metadata.return_value = {
            "display_name": "Jira", "description": "Jira", "icon_path": "",
            "tools": [{"name": "search"}],
        }
        request.app.state.toolset_registry = registry

        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=[
            {"_id": "i1", "orgId": "o1", "toolsetType": "jira", "instanceName": "My Jira"},
        ])
        bridge_cas(config_service)

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}):
            result = await get_toolset_instances(request, page=1, limit=50, search=None, config_service=config_service)
            assert result["status"] == "success"
            assert len(result["instances"]) == 1

    @pytest.mark.asyncio
    async def test_with_search(self) -> None:
        from app.api.routes.toolsets import get_toolset_instances

        request = MagicMock()
        registry = MagicMock()
        registry.get_toolset_metadata.return_value = {
            "display_name": "Jira", "description": "", "icon_path": "", "tools": [],
        }
        request.app.state.toolset_registry = registry

        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=[
            {"_id": "i1", "orgId": "o1", "toolsetType": "jira", "instanceName": "My Jira"},
            {"_id": "i2", "orgId": "o1", "toolsetType": "slack", "instanceName": "My Slack"},
        ])
        bridge_cas(config_service)

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}):
            result = await get_toolset_instances(request, page=1, limit=50, search="jira", config_service=config_service)
            assert len(result["instances"]) == 1


class TestGetToolsetInstance:
    @pytest.mark.asyncio
    async def test_found(self) -> None:
        from app.api.routes.toolsets import get_toolset_instance

        request = MagicMock()
        registry = MagicMock()
        registry.get_toolset_metadata.return_value = {
            "display_name": "Jira", "description": "", "icon_path": "",
            "supported_auth_types": ["OAUTH"], "tools": [],
        }
        request.app.state.toolset_registry = registry

        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=[
            {"_id": "i1", "orgId": "o1", "toolsetType": "jira", "authType": "API_TOKEN"},
        ])
        bridge_cas(config_service)

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._check_user_is_admin", new_callable=AsyncMock, return_value=False):

            result = await get_toolset_instance("i1", request, config_service=config_service)
            assert result["status"] == "success"

    @pytest.mark.asyncio
    async def test_not_found(self) -> None:
        from app.api.routes.toolsets import get_toolset_instance

        request = MagicMock()

        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=[])
        bridge_cas(config_service)

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._check_user_is_admin", new_callable=AsyncMock, return_value=False):

            with pytest.raises(HTTPException) as exc:
                await get_toolset_instance("missing", request, config_service=config_service)
            assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_admin_gets_oauth_config(self) -> None:
        from app.api.routes.toolsets import get_toolset_instance

        request = MagicMock()
        registry = MagicMock()
        registry.get_toolset_metadata.return_value = {
            "display_name": "Jira", "description": "", "icon_path": "",
            "supported_auth_types": ["OAUTH"], "tools": [],
        }
        request.app.state.toolset_registry = registry

        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=[
            {"_id": "i1", "orgId": "o1", "toolsetType": "jira", "authType": "OAUTH", "oauthConfigId": "cfg-1"},
        ])
        bridge_cas(config_service)
        config_service.list_keys_in_directory = AsyncMock(return_value=["key1", "key2"])

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._check_user_is_admin", new_callable=AsyncMock, return_value=True), \
             patch("app.api.routes.toolsets._get_oauth_config_by_id", new_callable=AsyncMock, return_value={
                 "_id": "cfg-1", "oauthInstanceName": "My OAuth",
                 "config": {"clientId": "cid", "clientSecret": "cs"},
             }):

            result = await get_toolset_instance("i1", request, config_service=config_service)
            assert result["instance"].get("oauthConfig") is not None
            assert result["instance"]["authenticatedUserCount"] == 2


class TestDeleteToolsetInstance:
    @pytest.mark.asyncio
    async def test_non_admin_rejected(self) -> None:
        from app.api.routes.toolsets import delete_toolset_instance

        request = MagicMock()
        config_service = AsyncMock()

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._check_user_is_admin", new_callable=AsyncMock, return_value=False):

            with pytest.raises(HTTPException) as exc:
                await delete_toolset_instance("i1", request, config_service=config_service)
            assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_not_found(self) -> None:
        from app.api.routes.toolsets import delete_toolset_instance

        request = MagicMock()
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=[])
        bridge_cas(config_service)

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._check_user_is_admin", new_callable=AsyncMock, return_value=True):

            with pytest.raises(HTTPException) as exc:
                await delete_toolset_instance("missing", request, config_service=config_service)
            assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_in_use_blocked(self) -> None:
        from app.api.routes.toolsets import ToolsetInUseError, delete_toolset_instance

        request = MagicMock()
        graph_provider = MagicMock()
        graph_provider.check_toolset_instance_in_use = AsyncMock(return_value=["Agent 1"])
        request.app.state.graph_provider = graph_provider

        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=[
            {"_id": "i1", "orgId": "o1", "instanceName": "My Jira"},
        ])
        bridge_cas(config_service)

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._check_user_is_admin", new_callable=AsyncMock, return_value=True):

            with pytest.raises(ToolsetInUseError):
                await delete_toolset_instance("i1", request, config_service=config_service)

    @pytest.mark.asyncio
    async def test_success(self) -> None:
        from app.api.routes.toolsets import delete_toolset_instance

        request = MagicMock()
        graph_provider = MagicMock()
        graph_provider.check_toolset_instance_in_use = AsyncMock(return_value=[])
        request.app.state.graph_provider = graph_provider

        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=[
            {"_id": "i1", "orgId": "o1", "instanceName": "My Jira"},
        ])
        bridge_cas(config_service)
        config_service.set_config = AsyncMock()
        config_service.list_keys_in_directory = AsyncMock(return_value=[])

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._check_user_is_admin", new_callable=AsyncMock, return_value=True):

            result = await delete_toolset_instance("i1", request, config_service=config_service)
            assert result["status"] == "success"


# ===========================================================================
# Route handler tests — My Toolsets
# ===========================================================================


class TestGetMyToolsets:
    @pytest.mark.asyncio
    async def test_empty_instances(self) -> None:
        from app.api.routes.toolsets import get_my_toolsets

        request = MagicMock()
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=[])
        bridge_cas(config_service)

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}):
            result = await get_my_toolsets(
                request, search=None, page=1, limit=20,
                include_registry=False, toolset_type=None, auth_status=None,
                config_service=config_service,
            )
            assert result["status"] == "success"
            assert result["toolsets"] == []

    @pytest.mark.asyncio
    async def test_with_instances(self) -> None:
        from app.api.routes.toolsets import get_my_toolsets

        request = MagicMock()
        registry = MagicMock()
        registry.get_toolset_metadata.return_value = {
            "display_name": "Jira", "description": "", "icon_path": "",
            "category": "app", "supported_auth_types": ["OAUTH"], "tools": [],
        }
        registry.list_toolsets.return_value = []
        request.app.state.toolset_registry = registry

        config_service = AsyncMock()
        instances = [{"_id": "i1", "orgId": "o1", "toolsetType": "jira", "instanceName": "My Jira", "authType": "OAUTH"}]

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._load_toolset_instances", new_callable=AsyncMock, return_value=instances):
            result = await get_my_toolsets(
                request, search=None, page=1, limit=20,
                include_registry=False, toolset_type=None, auth_status=None,
                config_service=config_service,
            )
            assert result["status"] == "success"
            assert len(result["toolsets"]) == 1
            assert result["filterCounts"]["all"] == 1

    @pytest.mark.asyncio
    async def test_auth_status_filter(self) -> None:
        from app.api.routes.toolsets import get_my_toolsets

        request = MagicMock()
        registry = MagicMock()
        registry.get_toolset_metadata.return_value = {
            "display_name": "Jira", "description": "", "icon_path": "",
            "category": "app", "supported_auth_types": [], "tools": [],
        }
        registry.list_toolsets.return_value = []
        request.app.state.toolset_registry = registry

        config_service = AsyncMock()

        async def mock_get_config(path, default=None, use_cache=True):
            if "/services/toolsets/i1/" in str(path):
                return {"isAuthenticated": True}
            return default

        config_service.get_config = mock_get_config
        bridge_cas(config_service)
        instances = [
            {"_id": "i1", "orgId": "o1", "toolsetType": "jira", "instanceName": "Jira 1", "authType": "OAUTH"},
            {"_id": "i2", "orgId": "o1", "toolsetType": "slack", "instanceName": "Slack 1", "authType": "OAUTH"},
        ]

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._load_toolset_instances", new_callable=AsyncMock, return_value=instances):
            result = await get_my_toolsets(
                request, search=None, page=1, limit=20,
                include_registry=False, toolset_type=None, auth_status="authenticated",
                config_service=config_service,
            )
            assert result["filterCounts"]["all"] == 2
            assert all(t["isAuthenticated"] for t in result["toolsets"])


# ===========================================================================
# Route handler tests — User Authentication
# ===========================================================================


class TestAuthenticateToolsetInstance:
    @pytest.mark.asyncio
    async def test_success_api_token(self) -> None:
        from app.api.routes.toolsets import authenticate_toolset_instance

        request = MagicMock()
        request.body = AsyncMock(return_value=json.dumps({"auth": {"apiToken": "my-token"}}).encode())

        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=[
            {"_id": "i1", "orgId": "o1", "toolsetType": "jira", "authType": "API_TOKEN"},
        ])
        bridge_cas(config_service)
        config_service.set_config = AsyncMock()

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets.json_object", return_value={"auth": {"apiToken": "my-token"}}):

            result = await authenticate_toolset_instance("i1", request, config_service=config_service)
            assert result["status"] == "success"
            assert result["isAuthenticated"] is True

    @pytest.mark.asyncio
    async def test_not_found(self) -> None:
        from app.api.routes.toolsets import authenticate_toolset_instance

        request = MagicMock()
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=[])
        bridge_cas(config_service)

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}):
            with pytest.raises(HTTPException) as exc:
                await authenticate_toolset_instance("missing", request, config_service=config_service)
            assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_oauth_type_rejected(self) -> None:
        from app.api.routes.toolsets import authenticate_toolset_instance

        request = MagicMock()
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=[
            {"_id": "i1", "orgId": "o1", "authType": "OAUTH"},
        ])
        bridge_cas(config_service)

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}):
            with pytest.raises(HTTPException) as exc:
                await authenticate_toolset_instance("i1", request, config_service=config_service)
            assert exc.value.status_code == 400


class TestLumosApiTokenAuthentication:
    """Lumos is checked against its real registry schema: the key the form sends must
    pass the authenticate route, and the record saved must build a Lumos client."""

    @pytest.fixture
    def lumos_request(self, monkeypatch: pytest.MonkeyPatch) -> MagicMock:
        from app.agents.registry.toolset_registry import ToolsetRegistry

        # The registry is a process-wide singleton; a fresh one keeps this test's discovery to itself.
        monkeypatch.setattr(ToolsetRegistry, "_instance", None)
        registry = ToolsetRegistry()
        registry.discover_toolsets(["app.agents.actions.lumos.lumos"])
        # The file-wide stub stands in for the registry lookup; here the route reads Lumos's own declared fields.
        from app.api.routes import toolsets

        monkeypatch.setattr(
            toolsets,
            "_declared_auth_fields",
            lambda request, instance: {
                field["name"]
                for field in toolsets._declared_schema_fields(request, instance.get("toolsetType", ""), instance.get("authType", ""))
            },
        )
        request = MagicMock()
        request.app.state.toolset_registry = registry
        return request

    @staticmethod
    def _lumos_instances() -> AsyncMock:
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=[
            {"_id": "i1", "orgId": "o1", "toolsetType": "lumos", "authType": "API_TOKEN"},
        ])
        return config_service

    @staticmethod
    def _saved_record(config_service: AsyncMock) -> dict[str, object]:
        """The record the route stored: written whole with set_config, or by an update_config mutator."""
        if config_service.update_config.await_count:
            return config_service.update_config.await_args.args[1](None)
        return config_service.set_config.await_args.args[1]

    @pytest.mark.asyncio
    async def test_the_key_saves_and_builds_a_lumos_client(self, lumos_request: MagicMock) -> None:
        from app.api.routes.toolsets import authenticate_toolset_instance
        from app.sources.client.lumos.lumos import LumosClient

        metadata = lumos_request.app.state.toolset_registry.get_toolset_metadata("lumos")
        fields = metadata["config"]["auth"]["schemas"]["API_TOKEN"]["fields"]
        # What the form sends: one value per field the schema declares.
        body = {"auth": {field["name"]: "lumos-key" for field in fields}}
        lumos_request.body = AsyncMock(return_value=json.dumps(body).encode())
        config_service = self._lumos_instances()

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}):
            result = await authenticate_toolset_instance("i1", lumos_request, config_service=config_service)

        assert result["isAuthenticated"] is True
        wrapper = await LumosClient.build_from_toolset(self._saved_record(config_service), logging.getLogger("test"))
        assert wrapper.get_client().get_token() == "lumos-key"

    @pytest.mark.asyncio
    async def test_the_old_api_key_field_is_refused(self, lumos_request: MagicMock) -> None:
        from app.api.routes.toolsets import authenticate_toolset_instance

        lumos_request.body = AsyncMock(return_value=json.dumps({"auth": {"apiKey": "lumos-key"}}).encode())

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}):
            with pytest.raises(HTTPException) as exc:
                await authenticate_toolset_instance("i1", lumos_request, config_service=self._lumos_instances())
        assert (exc.value.status_code, exc.value.detail) == (400, "Unexpected credential fields for this toolset: apiKey")


class TestUpdateToolsetCredentials:
    @pytest.mark.asyncio
    async def test_success(self) -> None:
        from app.api.routes.toolsets import update_toolset_credentials

        request = MagicMock()
        request.body = AsyncMock(return_value=json.dumps({"auth": {"apiToken": "new-token"}}).encode())

        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value={"isAuthenticated": True, "auth": {"apiToken": "old-token"}})
        bridge_cas(config_service)
        config_service.set_config = AsyncMock()

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets.json_object", return_value={"auth": {"apiToken": "new-token"}}):

            result = await update_toolset_credentials("i1", request, config_service=config_service)
            assert result["status"] == "success"

    @pytest.mark.asyncio
    async def test_no_existing_raises(self) -> None:
        from app.api.routes.toolsets import update_toolset_credentials

        request = MagicMock()
        request.body = AsyncMock(return_value=json.dumps({"auth": {"apiToken": "t"}}).encode())

        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=None)
        bridge_cas(config_service)

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets.json_object", return_value={"auth": {"apiToken": "t"}}):

            with pytest.raises(HTTPException) as exc:
                await update_toolset_credentials("i1", request, config_service=config_service)
            assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_empty_auth_raises(self) -> None:
        from app.api.routes.toolsets import update_toolset_credentials

        request = MagicMock()
        request.body = AsyncMock(return_value=b'{"auth":{}}')

        config_service = AsyncMock()

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets.json_object", return_value={"auth": {}}):

            with pytest.raises(HTTPException) as exc:
                await update_toolset_credentials("i1", request, config_service=config_service)
            assert exc.value.status_code == 400


class TestRemoveToolsetCredentials:
    @pytest.mark.asyncio
    async def test_success(self) -> None:
        from app.api.routes.toolsets import remove_toolset_credentials

        request = MagicMock()
        config_service = AsyncMock()
        config_service.delete_config = AsyncMock()

        mock_startup = MagicMock()
        mock_refresh = MagicMock()
        mock_startup.get_toolset_token_refresh_service.return_value = mock_refresh

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.connectors.core.base.token_service.startup_service.startup_service", mock_startup):

            result = await remove_toolset_credentials("i1", request, config_service=config_service)
            assert result["status"] == "success"


class TestReauthenticateToolsetInstance:
    @pytest.mark.asyncio
    async def test_success(self) -> None:
        from app.api.routes.toolsets import reauthenticate_toolset_instance

        request = MagicMock()
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=[
            {"_id": "i1", "orgId": "o1"},
        ])
        bridge_cas(config_service)
        config_service.delete_config = AsyncMock()

        mock_startup = MagicMock()
        mock_refresh = MagicMock()
        mock_startup.get_toolset_token_refresh_service.return_value = mock_refresh

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.connectors.core.base.token_service.startup_service.startup_service", mock_startup):

            result = await reauthenticate_toolset_instance("i1", request, config_service=config_service)
            assert result["status"] == "success"

    @pytest.mark.asyncio
    async def test_not_found(self) -> None:
        from app.api.routes.toolsets import reauthenticate_toolset_instance

        request = MagicMock()
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=[])
        bridge_cas(config_service)

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}):
            with pytest.raises(HTTPException) as exc:
                await reauthenticate_toolset_instance("missing", request, config_service=config_service)
            assert exc.value.status_code == 404


# ===========================================================================
# Route handler tests — OAuth Configs Admin
# ===========================================================================


class TestListToolsetOAuthConfigs:
    @pytest.mark.asyncio
    async def test_admin_sees_secrets(self) -> None:
        from app.api.routes.toolsets import list_toolset_oauth_configs

        request = MagicMock()
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=[
            {"_id": "cfg-1", "orgId": "o1", "oauthInstanceName": "My Config",
             "config": {"clientId": "cid", "clientSecret": "cs"}},
        ])
        bridge_cas(config_service)

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._check_user_is_admin", new_callable=AsyncMock, return_value=True):

            result = await list_toolset_oauth_configs("jira", request, config_service=config_service)
            assert result["status"] == "success"
            assert len(result["oauthConfigs"]) == 1
            assert result["oauthConfigs"][0]["clientId"] == "cid"

    @pytest.mark.asyncio
    async def test_non_admin_no_secrets(self) -> None:
        from app.api.routes.toolsets import list_toolset_oauth_configs

        request = MagicMock()
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=[
            {"_id": "cfg-1", "orgId": "o1", "oauthInstanceName": "My Config",
             "config": {"clientId": "cid", "clientSecret": "cs"}},
        ])
        bridge_cas(config_service)

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._check_user_is_admin", new_callable=AsyncMock, return_value=False):

            result = await list_toolset_oauth_configs("jira", request, config_service=config_service)
            assert result["status"] == "success"
            assert "clientId" not in result["oauthConfigs"][0]


class TestDeleteToolsetOAuthConfig:
    @pytest.mark.asyncio
    async def test_non_admin_rejected(self) -> None:
        from app.api.routes.toolsets import delete_toolset_oauth_config

        request = MagicMock()
        config_service = AsyncMock()

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._check_user_is_admin", new_callable=AsyncMock, return_value=False):

            with pytest.raises(HTTPException) as exc:
                await delete_toolset_oauth_config("jira", "cfg-1", request, config_service=config_service)
            assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_not_found(self) -> None:
        from app.api.routes.toolsets import delete_toolset_oauth_config

        request = MagicMock()
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=[])
        bridge_cas(config_service)

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._check_user_is_admin", new_callable=AsyncMock, return_value=True):

            with pytest.raises(HTTPException) as exc:
                await delete_toolset_oauth_config("jira", "missing", request, config_service=config_service)
            assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_in_use_blocked(self) -> None:
        from app.api.routes.toolsets import delete_toolset_oauth_config

        request = MagicMock()
        config_service = AsyncMock()

        async def mock_get_config(path, default=None, use_cache=True, **_kwargs):
            if "oauths" in path:
                return [{"_id": "cfg-1", "orgId": "o1"}]
            if "instances" in path:
                return [{"_id": "i1", "orgId": "o1", "oauthConfigId": "cfg-1", "instanceName": "My Jira"}]
            return default

        config_service.get_config = mock_get_config
        bridge_cas(config_service)

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._check_user_is_admin", new_callable=AsyncMock, return_value=True):

            with pytest.raises(HTTPException) as exc:
                await delete_toolset_oauth_config("jira", "cfg-1", request, config_service=config_service)
            assert exc.value.status_code == 409

    @pytest.mark.asyncio
    async def test_success(self) -> None:
        from app.api.routes.toolsets import delete_toolset_oauth_config

        request = MagicMock()
        config_service = AsyncMock()

        async def mock_get_config(path, default=None, use_cache=True, **_kwargs):
            if "oauths" in path:
                return [{"_id": "cfg-1", "orgId": "o1"}]
            if "instances" in path:
                return []
            return default

        config_service.get_config = mock_get_config
        bridge_cas(config_service)
        config_service.set_config = AsyncMock()

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._check_user_is_admin", new_callable=AsyncMock, return_value=True):

            result = await delete_toolset_oauth_config("jira", "cfg-1", request, config_service=config_service)
            assert result["status"] == "success"


# ===========================================================================
# Route handler tests — Instance Status
# ===========================================================================


class TestGetInstanceStatus:
    @pytest.mark.asyncio
    async def test_success_authenticated(self) -> None:
        from app.api.routes.toolsets import get_instance_status

        request = MagicMock()

        config_service = AsyncMock()

        async def mock_get_config(path, default=None, use_cache=True, **_kwargs):
            if "toolset-instances" in path:
                return [{"_id": "i1", "orgId": "o1", "instanceName": "My Jira", "toolsetType": "jira", "authType": "OAUTH"}]
            if "toolsets/i1/u1" in path:
                return {"isAuthenticated": True}
            return default

        config_service.get_config = mock_get_config
        bridge_cas(config_service)

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}):
            result = await get_instance_status("i1", request, config_service=config_service)
            assert result["status"] == "success"
            assert result["isAuthenticated"] is True

    @pytest.mark.asyncio
    async def test_none_auth_type_returns_authenticated_without_credentials(self) -> None:
        """NONE-auth toolsets do not require a stored credential record."""
        from app.api.routes.toolsets import get_instance_status

        request = MagicMock()
        config_service = AsyncMock()

        async def mock_get_config(path, default=None, **_kwargs):
            """Return the NONE-auth instance and no stored credentials."""
            if "toolset-instances" in path:
                return [
                    {
                        "_id": "i1",
                        "orgId": "o1",
                        "instanceName": "Calculator",
                        "toolsetType": "calculator",
                        "authType": "NONE",
                    }
                ]
            return None

        config_service.get_config = mock_get_config

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}):
            result = await get_instance_status("i1", request, config_service=config_service)

        assert result["isAuthenticated"] is True
        assert result["authType"] == "NONE"


    @pytest.mark.asyncio
    async def test_not_found(self) -> None:
        from app.api.routes.toolsets import get_instance_status

        request = MagicMock()
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=[])
        bridge_cas(config_service)

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}):
            with pytest.raises(HTTPException) as exc:
                await get_instance_status("missing", request, config_service=config_service)
            assert exc.value.status_code == 404


# ===========================================================================
# Route handler tests — OAuth Callback
# ===========================================================================


class TestHandleToolsetOAuthCallback:
    @pytest.mark.asyncio
    async def test_error_param(self) -> None:
        from app.api.routes.toolsets import handle_toolset_oauth_callback

        request = MagicMock()
        config_service = AsyncMock()

        result = await handle_toolset_oauth_callback(
            request, code=None, state=None, error="access_denied",
            config_service=config_service,
        )
        assert result["success"] is False
        assert "access_denied" in result["error"]

    @pytest.mark.asyncio
    async def test_missing_code(self) -> None:
        from app.api.routes.toolsets import handle_toolset_oauth_callback

        request = MagicMock()
        config_service = AsyncMock()

        result = await handle_toolset_oauth_callback(
            request, code=None, state="some-state", error=None,
            config_service=config_service,
        )
        assert result["success"] is False
        assert "missing_parameters" in result["error"]

    @pytest.mark.asyncio
    async def test_missing_state(self) -> None:
        from app.api.routes.toolsets import handle_toolset_oauth_callback

        request = MagicMock()
        config_service = AsyncMock()

        result = await handle_toolset_oauth_callback(
            request, code="auth-code", state=None, error=None,
            config_service=config_service,
        )
        assert result["success"] is False


# ===========================================================================
# Route handler tests — Update Toolset Instance
# ===========================================================================


class TestUpdateToolsetInstance:
    @pytest.mark.asyncio
    async def test_non_admin_rejected(self) -> None:
        from app.api.routes.toolsets import update_toolset_instance

        request = MagicMock()
        config_service = AsyncMock()

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._check_user_is_admin", new_callable=AsyncMock, return_value=False):

            with pytest.raises(HTTPException) as exc:
                await update_toolset_instance("i1", request, config_service=config_service)
            assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_not_found(self) -> None:
        from app.api.routes.toolsets import update_toolset_instance

        request = MagicMock()
        request.body = AsyncMock(return_value=b'{"instanceName":"New Name"}')

        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=[])
        bridge_cas(config_service)

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._check_user_is_admin", new_callable=AsyncMock, return_value=True), \
             patch("app.api.routes.toolsets.json_object", return_value={"instanceName": "New Name"}):

            with pytest.raises(HTTPException) as exc:
                await update_toolset_instance("missing", request, config_service=config_service)
            assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_rename_success(self) -> None:
        from app.api.routes.toolsets import update_toolset_instance

        request = MagicMock()
        request.body = AsyncMock(return_value=b'{"instanceName":"New Name"}')

        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=[
            {"_id": "i1", "orgId": "o1", "toolsetType": "jira", "instanceName": "Old Name", "authType": "API_TOKEN"},
        ])
        bridge_cas(config_service)
        config_service.set_config = AsyncMock()

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._check_user_is_admin", new_callable=AsyncMock, return_value=True), \
             patch("app.api.routes.toolsets.json_object", return_value={"instanceName": "New Name"}):

            result = await update_toolset_instance("i1", request, config_service=config_service)
            assert result["status"] == "success"
            assert result["instance"]["instanceName"] == "New Name"


# ===========================================================================
# Route handler tests — My Toolsets with registry
# ===========================================================================


class TestGetMyToolsetsWithRegistry:
    @pytest.mark.asyncio
    async def test_include_registry(self) -> None:
        from app.api.routes.toolsets import get_my_toolsets

        request = MagicMock()
        registry = MagicMock()
        registry.list_toolsets.return_value = ["jira", "slack"]

        def mock_meta(name):
            return {
                "name": name, "display_name": name.title(), "description": "",
                "icon_path": "", "category": "app",
                "supported_auth_types": ["OAUTH"], "tools": [{"name": "search"}],
            }

        registry.get_toolset_metadata.side_effect = mock_meta
        request.app.state.toolset_registry = registry

        config_service = AsyncMock()
        instances = [{"_id": "i1", "orgId": "o1", "toolsetType": "jira", "instanceName": "My Jira", "authType": "OAUTH"}]

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._load_toolset_instances", new_callable=AsyncMock, return_value=instances):
            result = await get_my_toolsets(
                request, search=None, page=1, limit=20,
                include_registry=True, toolset_type=None, auth_status=None,
                config_service=config_service,
            )
            assert result["status"] == "success"
            # Should have jira from instances + slack from registry
            types = [t["toolsetType"] for t in result["toolsets"]]
            assert "jira" in types
            assert "slack" in types


# ===========================================================================
# Route handler tests — Delete Toolset Instance with credentials
# ===========================================================================


class TestDeleteToolsetInstanceWithCredentials:
    @pytest.mark.asyncio
    async def test_delete_with_user_credentials(self) -> None:
        from app.api.routes.toolsets import delete_toolset_instance

        request = MagicMock()
        graph_provider = MagicMock()
        graph_provider.check_toolset_instance_in_use = AsyncMock(return_value=[])
        request.app.state.graph_provider = graph_provider

        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=[
            {"_id": "i1", "orgId": "o1", "instanceName": "My Jira"},
        ])
        bridge_cas(config_service)
        config_service.set_config = AsyncMock()
        config_service.list_keys_in_directory = AsyncMock(return_value=[
            "/services/toolsets/i1/user-1",
            "/services/toolsets/i1/user-2",
        ])
        config_service.delete_config = AsyncMock(return_value=True)

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._check_user_is_admin", new_callable=AsyncMock, return_value=True):

            result = await delete_toolset_instance("i1", request, config_service=config_service)
            assert result["status"] == "success"
            assert result["deletedCredentialsCount"] == 2

    @pytest.mark.asyncio
    async def test_graph_check_non_list_returns_error(self) -> None:
        from app.api.routes.toolsets import delete_toolset_instance

        request = MagicMock()
        graph_provider = MagicMock()
        graph_provider.check_toolset_instance_in_use = AsyncMock(return_value="not a list")
        request.app.state.graph_provider = graph_provider

        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=[
            {"_id": "i1", "orgId": "o1", "instanceName": "My Jira"},
        ])
        bridge_cas(config_service)

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._check_user_is_admin", new_callable=AsyncMock, return_value=True):

            with pytest.raises(HTTPException) as exc:
                await delete_toolset_instance("i1", request, config_service=config_service)
            assert exc.value.status_code == 500

    @pytest.mark.asyncio
    async def test_graph_check_exception_blocks_delete(self) -> None:
        from app.api.routes.toolsets import delete_toolset_instance

        request = MagicMock()
        graph_provider = MagicMock()
        graph_provider.check_toolset_instance_in_use = AsyncMock(side_effect=RuntimeError("db error"))
        request.app.state.graph_provider = graph_provider

        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=[
            {"_id": "i1", "orgId": "o1", "instanceName": "My Jira"},
        ])
        bridge_cas(config_service)

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._check_user_is_admin", new_callable=AsyncMock, return_value=True):

            with pytest.raises(HTTPException) as exc:
                await delete_toolset_instance("i1", request, config_service=config_service)
            assert exc.value.status_code == 500


# ===========================================================================
# Route handler tests — Update OAuth Config
# ===========================================================================


class TestUpdateToolsetOAuthConfig:
    @pytest.mark.asyncio
    async def test_non_admin_rejected(self) -> None:
        from app.api.routes.toolsets import update_toolset_oauth_config

        request = MagicMock()
        config_service = AsyncMock()

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._check_user_is_admin", new_callable=AsyncMock, return_value=False):

            with pytest.raises(HTTPException) as exc:
                await update_toolset_oauth_config("jira", "cfg-1", request, config_service=config_service)
            assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_not_found(self) -> None:
        from app.api.routes.toolsets import update_toolset_oauth_config

        request = MagicMock()
        request.body = AsyncMock(return_value=b'{"authConfig":{"clientId":"cid"}}')

        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=[])
        bridge_cas(config_service)

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._check_user_is_admin", new_callable=AsyncMock, return_value=True), \
             patch("app.api.routes.toolsets.json_object", return_value={"authConfig": {"clientId": "cid"}}):

            with pytest.raises(HTTPException) as exc:
                await update_toolset_oauth_config("jira", "missing", request, config_service=config_service)
            assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_success_with_deauth(self) -> None:
        from app.api.routes.toolsets import update_toolset_oauth_config

        request = MagicMock()
        request.body = AsyncMock(return_value=b'{"authConfig":{"clientId":"cid","clientSecret":"cs"}}')
        registry = MagicMock()
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = []
        mock_oauth = MagicMock()
        mock_oauth.authorize_url = "https://auth.example.com/authorize"
        mock_oauth.token_url = "https://auth.example.com/token"
        mock_oauth.redirect_uri = "/cb"
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = None
        mock_oauth.token_access_type = None
        mock_oauth.scope_parameter_name = "scope"
        mock_oauth.token_response_path = None
        registry.get_toolset_metadata.return_value = {
            "config": {"_oauth_configs": {"OAUTH": mock_oauth}},
        }
        request.app.state.toolset_registry = registry

        config_service = AsyncMock()

        call_count = [0]

        async def mock_get_config(path, default=None, use_cache=True, **_kwargs):
            if "oauths" in path:
                call_count[0] += 1
                if call_count[0] == 1:
                    # First call: _get_oauth_config_by_id
                    return [{"_id": "cfg-1", "orgId": "o1", "oauthInstanceName": "My Config", "config": {"clientId": "old"}}]
                else:
                    # Subsequent calls: _get_oauth_configs_for_type
                    return [{"_id": "cfg-1", "orgId": "o1", "oauthInstanceName": "My Config", "config": {"clientId": "old"}}]
            if "instances" in path:
                return [{"_id": "i1", "orgId": "o1", "oauthConfigId": "cfg-1"}]
            if "endpoints" in path:
                return {"frontend": {"publicEndpoint": "http://localhost:3001"}}
            return default

        config_service.get_config = mock_get_config
        bridge_cas(config_service)
        config_service.set_config = AsyncMock()
        config_service.list_keys_in_directory = AsyncMock(return_value=[])

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._check_user_is_admin", new_callable=AsyncMock, return_value=True), \
             patch("app.api.routes.toolsets.json_object", return_value={"authConfig": {"clientId": "cid", "clientSecret": "cs"}}):

            result = await update_toolset_oauth_config("jira", "cfg-1", request, config_service=config_service)
            assert result["status"] == "success"


# ===========================================================================
# Route handler tests — Authenticate with BASIC_AUTH
# ===========================================================================


class TestAuthenticateBasicAuth:
    @pytest.mark.asyncio
    async def test_basic_auth_success(self) -> None:
        from app.api.routes.toolsets import authenticate_toolset_instance

        request = MagicMock()
        request.body = AsyncMock(return_value=json.dumps({"auth": {"username": "admin", "password": "pass123"}}).encode())

        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=[
            {"_id": "i1", "orgId": "o1", "toolsetType": "jira", "authType": "BASIC_AUTH"},
        ])
        bridge_cas(config_service)
        config_service.set_config = AsyncMock()

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets.json_object", return_value={"auth": {"username": "admin", "password": "pass123"}}):

            result = await authenticate_toolset_instance("i1", request, config_service=config_service)
            assert result["status"] == "success"

    @pytest.mark.asyncio
    async def test_empty_credentials_rejected(self) -> None:
        from app.api.routes.toolsets import authenticate_toolset_instance

        request = MagicMock()
        request.body = AsyncMock(return_value=b'{}')

        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=[
            {"_id": "i1", "orgId": "o1", "authType": "API_TOKEN"},
        ])
        bridge_cas(config_service)

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets.json_object", return_value={}):

            with pytest.raises(HTTPException) as exc:
                await authenticate_toolset_instance("i1", request, config_service=config_service)
            assert exc.value.status_code == 400


# ===========================================================================
# Route handler tests — Create Toolset Instance (full body)
# ===========================================================================


class TestCreateToolsetInstanceFull:
    @pytest.mark.asyncio
    async def test_success_with_api_token(self) -> None:
        from app.api.routes.toolsets import create_toolset_instance

        request = MagicMock()
        request.body = AsyncMock(return_value=json.dumps({
            "instanceName": "My Jira",
            "toolsetType": "jira",
            "authType": "API_TOKEN",
        }).encode())
        registry = MagicMock()
        registry.get_toolset_metadata.return_value = {
            "name": "jira", "display_name": "Jira",
            "supported_auth_types": ["API_TOKEN", "OAUTH"],
            "tools": [],
        }
        request.app.state.toolset_registry = registry

        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=[])
        bridge_cas(config_service)
        config_service.set_config = AsyncMock()

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._check_user_is_admin", new_callable=AsyncMock, return_value=True), \
             patch("app.api.routes.toolsets.json_object", return_value={
                 "instanceName": "My Jira", "toolsetType": "jira", "authType": "API_TOKEN",
             }):

            result = await create_toolset_instance(request, config_service=config_service)
            assert result["status"] == "success"
            assert result["instance"]["instanceName"] == "My Jira"

    @pytest.mark.asyncio
    async def test_duplicate_name_rejected(self) -> None:
        from app.api.routes.toolsets import create_toolset_instance

        request = MagicMock()
        request.body = AsyncMock(return_value=b'{}')
        registry = MagicMock()
        registry.get_toolset_metadata.return_value = {
            "name": "jira", "supported_auth_types": ["API_TOKEN"], "tools": [],
        }
        request.app.state.toolset_registry = registry

        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=[
            {"_id": "existing", "orgId": "o1", "toolsetType": "jira", "instanceName": "My Jira"},
        ])
        bridge_cas(config_service)

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._check_user_is_admin", new_callable=AsyncMock, return_value=True), \
             patch("app.api.routes.toolsets.json_object", return_value={
                 "instanceName": "My Jira", "toolsetType": "jira", "authType": "API_TOKEN",
             }):

            with pytest.raises(HTTPException) as exc:
                await create_toolset_instance(request, config_service=config_service)
            assert exc.value.status_code == 409

    @pytest.mark.asyncio
    async def test_unsupported_auth_type_rejected(self) -> None:
        from app.api.routes.toolsets import create_toolset_instance

        request = MagicMock()
        request.body = AsyncMock(return_value=b'{}')
        registry = MagicMock()
        registry.get_toolset_metadata.return_value = {
            "name": "jira", "supported_auth_types": ["OAUTH"],
            "tools": [],
        }
        request.app.state.toolset_registry = registry

        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=[])
        bridge_cas(config_service)

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._check_user_is_admin", new_callable=AsyncMock, return_value=True), \
             patch("app.api.routes.toolsets.json_object", return_value={
                 "instanceName": "My Jira", "toolsetType": "jira", "authType": "BASIC_AUTH",
             }):

            with pytest.raises(HTTPException) as exc:
                await create_toolset_instance(request, config_service=config_service)
            assert exc.value.status_code == 400

    @pytest.mark.asyncio
    async def test_oauth_with_existing_config_id(self) -> None:
        from app.api.routes.toolsets import create_toolset_instance

        request = MagicMock()
        request.body = AsyncMock(return_value=b'{}')
        registry = MagicMock()
        registry.get_toolset_metadata.return_value = {
            "name": "jira", "supported_auth_types": ["OAUTH"], "tools": [],
        }
        request.app.state.toolset_registry = registry

        config_service = AsyncMock()

        async def mock_get_config(path, default=None, use_cache=True, **_kwargs):
            if "oauths" in path:
                return [{"_id": "cfg-1", "orgId": "o1"}]
            if "instances" in path:
                return []
            if "endpoints" in path:
                return {"frontend": {"publicEndpoint": "http://localhost:3001"}}
            return default

        config_service.get_config = mock_get_config
        bridge_cas(config_service)
        config_service.set_config = AsyncMock()

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._check_user_is_admin", new_callable=AsyncMock, return_value=True), \
             patch("app.api.routes.toolsets.json_object", return_value={
                 "instanceName": "My Jira", "toolsetType": "jira", "authType": "OAUTH",
                 "oauthConfigId": "cfg-1",
             }):

            result = await create_toolset_instance(request, config_service=config_service)
            assert result["status"] == "success"
            assert result["instance"].get("oauthConfigId") == "cfg-1"

    @pytest.mark.asyncio
    async def test_oauth_with_new_credentials(self) -> None:
        from app.api.routes.toolsets import create_toolset_instance

        request = MagicMock()
        request.body = AsyncMock(return_value=b'{}')
        registry = MagicMock()
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = []
        mock_oauth = MagicMock()
        mock_oauth.authorize_url = "https://auth.example.com/authorize"
        mock_oauth.token_url = "https://auth.example.com/token"
        mock_oauth.redirect_uri = "/cb"
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = None
        mock_oauth.token_access_type = None
        mock_oauth.scope_parameter_name = "scope"
        mock_oauth.token_response_path = None
        registry.get_toolset_metadata.side_effect = lambda name, serialize=True: {
            "name": "jira", "display_name": "Jira",
            "supported_auth_types": ["OAUTH"], "tools": [],
            "config": {"_oauth_configs": {"OAUTH": mock_oauth}},
        }
        request.app.state.toolset_registry = registry

        config_service = AsyncMock()

        async def mock_get_config(path, default=None, use_cache=True, **_kwargs):
            if "oauths" in path:
                return []
            if "instances" in path:
                return []
            if "endpoints" in path:
                return {"frontend": {"publicEndpoint": "http://localhost:3001"}}
            return default

        config_service.get_config = mock_get_config
        bridge_cas(config_service)
        config_service.set_config = AsyncMock()

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._check_user_is_admin", new_callable=AsyncMock, return_value=True), \
             patch("app.api.routes.toolsets.json_object", return_value={
                 "instanceName": "My Jira", "toolsetType": "jira", "authType": "OAUTH",
                 "authConfig": {"clientId": "cid", "clientSecret": "cs"},
             }):

            result = await create_toolset_instance(request, config_service=config_service)
            assert result["status"] == "success"


# ===========================================================================
# Route handler tests — Update Toolset Instance with OAuth
# ===========================================================================


class TestUpdateToolsetInstanceOAuth:
    @pytest.mark.asyncio
    async def test_oauth_config_switch(self) -> None:
        from app.api.routes.toolsets import update_toolset_instance

        request = MagicMock()
        request.body = AsyncMock(return_value=b'{"oauthConfigId":"cfg-2"}')

        config_service = AsyncMock()

        async def mock_get_config(path, default=None, use_cache=True, **_kwargs):
            if "instances" in path:
                return [{"_id": "i1", "orgId": "o1", "toolsetType": "jira", "instanceName": "My Jira", "authType": "OAUTH", "oauthConfigId": "cfg-1"}]
            if "oauths" in path:
                return [{"_id": "cfg-2", "orgId": "o1"}]
            if "endpoints" in path:
                return {"frontend": {"publicEndpoint": "http://localhost:3001"}}
            return default

        config_service.get_config = mock_get_config
        bridge_cas(config_service)
        config_service.set_config = AsyncMock()
        config_service.list_keys_in_directory = AsyncMock(return_value=[])

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._check_user_is_admin", new_callable=AsyncMock, return_value=True), \
             patch("app.api.routes.toolsets.json_object", return_value={"oauthConfigId": "cfg-2"}):

            result = await update_toolset_instance("i1", request, config_service=config_service)
            assert result["status"] == "success"
            assert result["instance"]["oauthConfigId"] == "cfg-2"

    @pytest.mark.asyncio
    async def test_name_conflict_on_rename(self) -> None:
        from app.api.routes.toolsets import update_toolset_instance

        request = MagicMock()
        request.body = AsyncMock(return_value=b'{"instanceName":"Existing Jira"}')

        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=[
            {"_id": "i1", "orgId": "o1", "toolsetType": "jira", "instanceName": "My Jira", "authType": "API_TOKEN"},
            {"_id": "i2", "orgId": "o1", "toolsetType": "jira", "instanceName": "Existing Jira", "authType": "API_TOKEN"},
        ])
        bridge_cas(config_service)

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._check_user_is_admin", new_callable=AsyncMock, return_value=True), \
             patch("app.api.routes.toolsets.json_object", return_value={"instanceName": "Existing Jira"}):

            with pytest.raises(HTTPException) as exc:
                await update_toolset_instance("i1", request, config_service=config_service)
            assert exc.value.status_code == 409


# ===========================================================================
# Additional coverage - toolsets error paths, OAuth, CRUD
# ===========================================================================

class TestGetOauthCredentialsEdgeCases:
    @pytest.mark.asyncio
    async def test_logger_debug_on_legacy(self) -> None:
        from app.api.routes.toolset_resolvers import get_oauth_credentials_for_toolset
        log = MagicMock()
        config = {"auth": {"clientId": "id", "clientSecret": "s"}, "toolsetType": "jira"}
        result = await get_oauth_credentials_for_toolset(config, AsyncMock(), logger=log)
        assert result["clientId"] == "id"
        log.debug.assert_called()

    @pytest.mark.asyncio
    async def test_missing_instance_in_list(self) -> None:
        from app.api.routes.toolset_resolvers import get_oauth_credentials_for_toolset
        cs = AsyncMock()
        async def mock_gc(path, default=None, use_cache=True):
            if "instances" in path:
                return [{"_id": "other"}]
            return default
        cs.get_config = mock_gc
        bridge_cas(cs)
        config = {"toolsetType": "jira", "instanceId": "inst-1", "auth": {}}
        with pytest.raises(ValueError, match="No oauthConfigId"):
            await get_oauth_credentials_for_toolset(config, cs)

    @pytest.mark.asyncio
    async def test_instance_fetch_exception(self) -> None:
        from app.api.routes.toolset_resolvers import get_oauth_credentials_for_toolset
        cs = AsyncMock()
        async def mock_gc(path, default=None, use_cache=True):
            if "instances" in path:
                raise RuntimeError("fail")
            return default
        cs.get_config = mock_gc
        bridge_cas(cs)
        config = {"toolsetType": "jira", "instanceId": "inst-1", "auth": {}}
        with pytest.raises(ValueError, match="No oauthConfigId"):
            await get_oauth_credentials_for_toolset(config, cs, logger=MagicMock())

    @pytest.mark.asyncio
    async def test_oauth_config_not_found_with_logger(self) -> None:
        from app.api.routes.toolset_resolvers import get_oauth_credentials_for_toolset
        cs = AsyncMock()
        async def mock_gc(path, default=None, use_cache=True):
            if "oauths" in path:
                return [{"_id": "other", "config": {}}]
            return default
        cs.get_config = mock_gc
        bridge_cas(cs)
        config = {"toolsetType": "jira", "oauthConfigId": "missing", "auth": {}}
        with pytest.raises(ValueError, match="not found"):
            await get_oauth_credentials_for_toolset(config, cs, logger=MagicMock())

    @pytest.mark.asyncio
    async def test_non_dict_config_data(self) -> None:
        from app.api.routes.toolset_resolvers import get_oauth_credentials_for_toolset
        cs = AsyncMock()
        async def mock_gc(path, default=None, use_cache=True):
            if "oauths" in path:
                return [{"_id": "cfg1", "config": "not a dict"}]
            return default
        cs.get_config = mock_gc
        bridge_cas(cs)
        config = {"toolsetType": "jira", "oauthConfigId": "cfg1", "auth": {}}
        with pytest.raises(ValueError, match="invalid or empty"):
            await get_oauth_credentials_for_toolset(config, cs)


class TestEncodeDecodeStateFields:
    def test_encode_state(self) -> None:
        from app.api.routes.toolsets import _encode_state_with_instance
        result = _encode_state_with_instance("orig_state", "inst-1", "user-1")
        assert isinstance(result, str)

    def test_decode_state(self) -> None:
        from app.api.routes.toolsets import (
            _decode_state_with_instance,
            _encode_state_with_instance,
        )
        encoded = _encode_state_with_instance("orig", "inst-1", "user-1")
        decoded = _decode_state_with_instance(encoded)
        assert decoded["state"] == "orig"
        assert decoded["instance_id"] == "inst-1"

    def test_decode_invalid_json(self) -> None:
        import base64

        from app.api.routes.toolsets import (
            OAuthConfigError,
            _decode_state_with_instance,
        )
        encoded = base64.urlsafe_b64encode(b"not json").decode()
        with pytest.raises(OAuthConfigError, match="not valid JSON"):
            _decode_state_with_instance(encoded)

    def test_decode_missing_fields(self) -> None:
        import base64

        from app.api.routes.toolsets import (
            OAuthConfigError,
            _decode_state_with_instance,
        )
        encoded = base64.urlsafe_b64encode(b'{"state":"s"}').decode()
        with pytest.raises(OAuthConfigError, match="Missing required"):
            _decode_state_with_instance(encoded)

    def test_encode_failure(self) -> None:
        from app.api.routes.toolsets import (
            OAuthConfigError,
            _encode_state_with_instance,
        )
        with patch("json.dumps", side_effect=Exception("fail")):
            with pytest.raises(OAuthConfigError):
                _encode_state_with_instance("s", "i", "u")


class TestApplyTenantToMicrosoftUrl:
    def test_non_microsoft_url(self) -> None:
        from app.api.routes.toolsets import _apply_tenant_to_microsoft_oauth_url
        assert _apply_tenant_to_microsoft_oauth_url("https://example.com/auth", "tenant") == "https://example.com/auth"

    def test_empty_url(self) -> None:
        from app.api.routes.toolsets import _apply_tenant_to_microsoft_oauth_url
        assert _apply_tenant_to_microsoft_oauth_url("", "tenant") == ""

    def test_none_url(self) -> None:
        from app.api.routes.toolsets import _apply_tenant_to_microsoft_oauth_url
        assert _apply_tenant_to_microsoft_oauth_url(None, "tenant") is None

    def test_common_tenant_noop(self) -> None:
        from app.api.routes.toolsets import _apply_tenant_to_microsoft_oauth_url
        url = "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"
        assert _apply_tenant_to_microsoft_oauth_url(url, "common") == url

    def test_empty_tenant_noop(self) -> None:
        from app.api.routes.toolsets import _apply_tenant_to_microsoft_oauth_url
        url = "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"
        assert _apply_tenant_to_microsoft_oauth_url(url, "") == url

    def test_custom_tenant(self) -> None:
        from app.api.routes.toolsets import _apply_tenant_to_microsoft_oauth_url
        url = "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"
        result = _apply_tenant_to_microsoft_oauth_url(url, "my-tenant-id")
        assert "my-tenant-id" in result
        assert "common" not in result


class TestCheckInstanceNameConflictExcludeId:
    def test_no_conflict(self) -> None:
        from app.api.routes.toolsets import _check_instance_name_conflict
        instances = [{"orgId": "o1", "toolsetType": "jira", "instanceName": "Existing"}]
        assert _check_instance_name_conflict(instances, "New", "o1", "jira") is False

    def test_conflict_same_type(self) -> None:
        from app.api.routes.toolsets import _check_instance_name_conflict
        instances = [{"orgId": "o1", "toolsetType": "jira", "instanceName": "Existing"}]
        assert _check_instance_name_conflict(instances, "existing", "o1", "jira") is True

    def test_no_conflict_different_type(self) -> None:
        from app.api.routes.toolsets import _check_instance_name_conflict
        instances = [{"orgId": "o1", "toolsetType": "slack", "instanceName": "My Slack"}]
        assert _check_instance_name_conflict(instances, "My Slack", "o1", "jira") is False

    def test_no_conflict_different_org(self) -> None:
        from app.api.routes.toolsets import _check_instance_name_conflict
        instances = [{"orgId": "o2", "toolsetType": "jira", "instanceName": "My Jira"}]
        assert _check_instance_name_conflict(instances, "My Jira", "o1", "jira") is False

    def test_exclude_id(self) -> None:
        from app.api.routes.toolsets import _check_instance_name_conflict
        instances = [{"_id": "i1", "orgId": "o1", "toolsetType": "jira", "instanceName": "My Jira"}]
        assert _check_instance_name_conflict(instances, "My Jira", "o1", "jira", exclude_id="i1") is False

    def test_exclude_id_still_conflicts_with_other(self) -> None:
        from app.api.routes.toolsets import _check_instance_name_conflict
        instances = [
            {"_id": "i1", "orgId": "o1", "toolsetType": "jira", "instanceName": "My Jira"},
            {"_id": "i2", "orgId": "o1", "toolsetType": "jira", "instanceName": "My Jira"},
        ]
        assert _check_instance_name_conflict(instances, "My Jira", "o1", "jira", exclude_id="i1") is True


class TestCheckOauthNameConflictScopes:
    def test_no_conflict(self) -> None:
        from app.api.routes.toolsets import _check_oauth_name_conflict
        configs = [{"orgId": "o1", "oauthInstanceName": "Existing"}]
        assert _check_oauth_name_conflict(configs, "New", "o1") is False

    def test_conflict(self) -> None:
        from app.api.routes.toolsets import _check_oauth_name_conflict
        configs = [{"orgId": "o1", "oauthInstanceName": "Existing"}]
        assert _check_oauth_name_conflict(configs, "existing", "o1") is True

    def test_different_org(self) -> None:
        from app.api.routes.toolsets import _check_oauth_name_conflict
        configs = [{"orgId": "o2", "oauthInstanceName": "Existing"}]
        assert _check_oauth_name_conflict(configs, "Existing", "o1") is False

    def test_exclude_id(self) -> None:
        from app.api.routes.toolsets import _check_oauth_name_conflict
        configs = [{"_id": "c1", "orgId": "o1", "oauthInstanceName": "Existing"}]
        assert _check_oauth_name_conflict(configs, "Existing", "o1", exclude_id="c1") is False


class TestFormatToolsetDataBasic:
    def test_basic_format(self) -> None:
        from app.api.routes.toolsets import _format_toolset_data
        metadata = {"display_name": "Jira", "description": "D", "category": "app", "group": "dev", "icon_path": "/icon.png", "supported_auth_types": ["OAUTH"], "tools": [{"name": "search"}]}
        result = _format_toolset_data("jira", metadata)
        assert result["name"] == "jira"
        assert result["toolCount"] == 1
        assert "tools" not in result

    def test_with_tools(self) -> None:
        from app.api.routes.toolsets import _format_toolset_data
        metadata = {"display_name": "J", "description": "", "category": "app", "group": "", "icon_path": "", "supported_auth_types": [], "tools": [{"name": "search", "description": "S", "parameters": [], "returns": None, "tags": []}]}
        result = _format_toolset_data("jira", metadata, include_tools=True)
        assert len(result["tools"]) == 1
        assert result["tools"][0]["fullName"] == "jira.search"


class TestGetUserContextToolsets:
    def test_valid(self) -> None:
        from app.api.routes.toolsets import _get_user_context
        request = MagicMock()
        request.state.user = {"userId": "u1", "orgId": "o1"}
        request.headers = {}
        ctx = _get_user_context(request)
        assert ctx["user_id"] == "u1"

    def test_headers_are_ignored(self) -> None:
        from app.api.routes.toolsets import _get_user_context
        request = MagicMock()
        request.state.user = {}
        request.headers = {"X-User-Id": "u2", "X-Organization-Id": "o2"}
        with pytest.raises(HTTPException) as exc:
            _get_user_context(request)
        assert exc.value.status_code == 401

    def test_missing_user_id(self) -> None:
        from app.api.routes.toolsets import _get_user_context
        request = MagicMock()
        request.state.user = {}
        request.headers = {}
        with pytest.raises(HTTPException) as exc:
            _get_user_context(request)
        assert exc.value.status_code == 401


class TestGetRegistryAndGraphProvider:
    def test_registry_not_found(self) -> None:
        from app.api.routes.toolsets import _get_registry
        request = MagicMock()
        request.app.state = MagicMock(spec=[])
        with pytest.raises(HTTPException) as exc:
            _get_registry(request)
        assert exc.value.status_code == 500

    def test_graph_provider_not_found(self) -> None:
        from app.api.routes.toolsets import _get_graph_provider
        request = MagicMock()
        request.app.state = MagicMock(spec=[])
        with pytest.raises(HTTPException) as exc:
            _get_graph_provider(request)
        assert exc.value.status_code == 500


class TestGetToolsetMetadataErrors:
    def test_empty_type(self) -> None:
        from app.api.routes.toolsets import _get_toolset_metadata
        with pytest.raises(HTTPException) as exc:
            _get_toolset_metadata(MagicMock(), "")
        assert exc.value.status_code == 400

    def test_not_found(self) -> None:
        from app.api.routes.toolsets import ToolsetNotFoundError, _get_toolset_metadata
        registry = MagicMock()
        registry.get_toolset_metadata.return_value = None
        with pytest.raises(ToolsetNotFoundError):
            _get_toolset_metadata(registry, "nonexistent")

    def test_internal_toolset(self) -> None:
        from app.api.routes.toolsets import ToolsetNotFoundError, _get_toolset_metadata
        registry = MagicMock()
        registry.get_toolset_metadata.return_value = {"isInternal": True}
        with pytest.raises(ToolsetNotFoundError):
            _get_toolset_metadata(registry, "internal_tool")


class TestStoragePathHelpers:
    def test_instances_path(self) -> None:
        from app.api.routes.toolsets import _get_instances_path
        assert _get_instances_path("org-1") == "/services/toolset-instances"

    def test_user_auth_path(self) -> None:
        from app.api.routes.toolsets import _get_user_auth_path
        assert _get_user_auth_path("inst-1", "user-1") == "/services/toolsets/inst-1/user-1"

    def test_instance_users_prefix(self) -> None:
        from app.api.routes.toolsets import _get_instance_users_prefix
        assert _get_instance_users_prefix("inst-1") == "/services/toolsets/inst-1/"

    def test_oauth_config_path(self) -> None:
        from app.api.routes.toolsets import _get_toolset_oauth_config_path
        assert _get_toolset_oauth_config_path("JIRA") == "/services/oauths/toolsets/jira"


class TestLoadToolsetInstances:
    @pytest.mark.asyncio
    async def test_success(self) -> None:
        from app.api.routes.toolsets import _load_toolset_instances
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=[{"_id": "i1", "orgId": "o1"}])
        bridge_cas(cs)
        result = await _load_toolset_instances("o1", cs)
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_exception(self) -> None:
        from app.api.routes.toolsets import _load_toolset_instances
        cs = AsyncMock()
        cs.get_config = AsyncMock(side_effect=RuntimeError("fail"))
        bridge_cas(cs)
        with pytest.raises(HTTPException) as exc:
            await _load_toolset_instances("o1", cs)
        assert exc.value.status_code == 500


class TestDeauthAllInstanceUsers:
    @pytest.mark.asyncio
    async def test_no_users(self) -> None:
        from app.api.routes.toolsets import _deauth_all_instance_users
        cs = AsyncMock()
        cs.list_keys_in_directory = AsyncMock(return_value=[])
        result = await _deauth_all_instance_users("inst-1", cs)
        assert result == 0

    @pytest.mark.asyncio
    async def test_list_keys_exception(self) -> None:
        from app.api.routes.toolsets import _deauth_all_instance_users
        cs = AsyncMock()
        cs.list_keys_in_directory = AsyncMock(side_effect=Exception("fail"))
        result = await _deauth_all_instance_users("inst-1", cs)
        assert result == 0

    @pytest.mark.asyncio
    async def test_deauth_users(self) -> None:
        from app.api.routes.toolsets import _deauth_all_instance_users
        cs = AsyncMock()
        cs.list_keys_in_directory = AsyncMock(return_value=["/services/toolsets/inst-1/user-1"])
        cs.get_config = AsyncMock(return_value={"isAuthenticated": True})
        bridge_cas(cs)
        cs.set_config = AsyncMock()
        result = await _deauth_all_instance_users("inst-1", cs)
        assert result == 1


class TestGetOauthConfigsForType:
    @pytest.mark.asyncio
    async def test_success(self) -> None:
        from app.api.routes.toolsets import _get_oauth_configs_for_type
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=[{"_id": "c1"}])
        bridge_cas(cs)
        result = await _get_oauth_configs_for_type("jira", cs)
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_non_list(self) -> None:
        from app.api.routes.toolsets import _get_oauth_configs_for_type
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value="not a list")
        bridge_cas(cs)
        result = await _get_oauth_configs_for_type("jira", cs)
        assert result == []

    @pytest.mark.asyncio
    async def test_exception_is_raised(self) -> None:
        from app.api.routes.toolsets import _get_oauth_configs_for_type
        cs = AsyncMock()
        cs.get_config = AsyncMock(side_effect=Exception("fail"))
        bridge_cas(cs)
        with pytest.raises(Exception, match="fail"):  # not "no apps stored"
            await _get_oauth_configs_for_type("jira", cs)


class TestGetOauthConfigById:
    @pytest.mark.asyncio
    async def test_found(self) -> None:
        from app.api.routes.toolsets import _get_oauth_config_by_id
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=[{"_id": "c1", "orgId": "o1"}])
        bridge_cas(cs)
        result = await _get_oauth_config_by_id("jira", "c1", "o1", cs)
        assert result["_id"] == "c1"

    @pytest.mark.asyncio
    async def test_not_found(self) -> None:
        from app.api.routes.toolsets import _get_oauth_config_by_id
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=[{"_id": "c1", "orgId": "o2"}])
        bridge_cas(cs)
        result = await _get_oauth_config_by_id("jira", "c1", "o1", cs)
        assert result is None


class TestGenerateIds:
    def test_instance_id(self) -> None:
        from app.api.routes.toolsets import _generate_instance_id
        assert len(_generate_instance_id()) > 0

    def test_oauth_config_id(self) -> None:
        from app.api.routes.toolsets import _generate_oauth_config_id
        assert len(_generate_oauth_config_id()) > 0


# ---------------------------------------------------------------------------
# Coverage extension tests for toolsets.py
# ---------------------------------------------------------------------------


class TestGetOauthCredentialsDebugLogging:
    """Cover line 250 (logger.debug on successful fetch) and line 263 (logger.error on failure)."""

    @pytest.mark.asyncio
    async def test_success_logs_nothing_carrying_the_secret(self) -> None:
        from app.api.routes.toolset_resolvers import get_oauth_credentials_for_toolset
        mock_logger = MagicMock()
        cs = AsyncMock()

        async def mock_get_config(path, default=None, use_cache=True):
            if "oauths/toolsets" in path:
                return [{"_id": "cfg-1", "config": {"clientId": "cid", "clientSecret": "csec"}}]
            return default

        cs.get_config = mock_get_config
        bridge_cas(cs)
        config = {"toolsetType": "jira", "oauthConfigId": "cfg-1"}
        result = await get_oauth_credentials_for_toolset(config, cs, logger=mock_logger)
        assert result["clientId"] == "cid"
        assert "csec" not in str(mock_logger.mock_calls)

    @pytest.mark.asyncio
    async def test_an_unexpected_exception_is_raised_not_logged(self) -> None:
        from app.api.routes.toolset_resolvers import get_oauth_credentials_for_toolset
        mock_logger = MagicMock()
        cs = AsyncMock()
        cs.get_config = AsyncMock(side_effect=RuntimeError("connection dropped"))
        bridge_cas(cs)
        config = {"toolsetType": "jira", "oauthConfigId": "cfg-1"}
        with pytest.raises(ValueError, match="Failed to retrieve"):
            await get_oauth_credentials_for_toolset(config, cs, logger=mock_logger)
        mock_logger.error.assert_not_called()  # the caller logs the ValueError, once


class TestGetOauthCredentialsMissingOauthConfigIdWithLogger:
    """Cover lines 142 (legacy with logger) and 184/188 (instance fetch with logger)."""

    @pytest.mark.asyncio
    async def test_legacy_auth_with_logger(self) -> None:
        from app.api.routes.toolset_resolvers import get_oauth_credentials_for_toolset
        mock_logger = MagicMock()
        config = {"auth": {"clientId": "id1", "clientSecret": "sec1"}, "toolsetType": "slack"}
        result = await get_oauth_credentials_for_toolset(config, AsyncMock(), logger=mock_logger)
        assert result["clientId"] == "id1"
        mock_logger.debug.assert_called()

    @pytest.mark.asyncio
    async def test_fetches_oauth_from_instance_with_logger(self) -> None:
        from app.api.routes.toolset_resolvers import get_oauth_credentials_for_toolset
        mock_logger = MagicMock()
        cs = AsyncMock()

        async def mock_get_config(path, default=None, use_cache=True):
            if path == "/services/toolset-instances":
                return [{"_id": "inst-1", "oauthConfigId": "oc-1"}]
            if "oauths/toolsets" in path:
                return [{"_id": "oc-1", "config": {"clientId": "cid", "clientSecret": "csec"}}]
            return default

        cs.get_config = mock_get_config
        bridge_cas(cs)
        config = {"toolsetType": "google", "instanceId": "inst-1", "auth": {}}
        result = await get_oauth_credentials_for_toolset(config, cs, logger=mock_logger)
        assert result["clientId"] == "cid"
        # Logger should have been called with warning about missing oauthConfigId
        mock_logger.warning.assert_called()

    @pytest.mark.asyncio
    async def test_instance_fetch_exception_with_logger(self) -> None:
        from app.api.routes.toolset_resolvers import get_oauth_credentials_for_toolset
        mock_logger = MagicMock()
        cs = AsyncMock()
        cs.get_config = AsyncMock(side_effect=Exception("etcd down"))
        bridge_cas(cs)
        config = {"toolsetType": "google", "instanceId": "inst-1", "auth": {}}
        with pytest.raises(ValueError, match="No oauthConfigId"):
            await get_oauth_credentials_for_toolset(config, cs, logger=mock_logger)
        mock_logger.warning.assert_called()


class TestGetToolsetById:
    """Cover get_toolset_by_id function."""

    @pytest.mark.asyncio
    async def test_found(self) -> None:
        from app.api.routes.toolset_resolvers import get_toolset_by_id
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=[{"_id": "inst-1", "name": "Jira"}])
        bridge_cas(cs)
        result = await get_toolset_by_id("inst-1", cs)
        assert result["_id"] == "inst-1"

    @pytest.mark.asyncio
    async def test_not_found(self) -> None:
        from app.api.routes.toolset_resolvers import get_toolset_by_id
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=[{"_id": "other"}])
        bridge_cas(cs)
        result = await get_toolset_by_id("inst-1", cs)
        assert result is None

    @pytest.mark.asyncio
    async def test_non_list_result(self) -> None:
        from app.api.routes.toolset_resolvers import get_toolset_by_id
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value="not-a-list")
        bridge_cas(cs)
        result = await get_toolset_by_id("inst-1", cs)
        assert result is None

    @pytest.mark.asyncio
    async def test_exception_returns_none(self) -> None:
        from app.api.routes.toolset_resolvers import get_toolset_by_id
        cs = AsyncMock()
        cs.get_config = AsyncMock(side_effect=RuntimeError("boom"))
        bridge_cas(cs)
        result = await get_toolset_by_id("inst-1", cs)
        assert result is None


class TestBuildOAuthConfigPassthrough:
    """Cover lines 794-813 in _build_oauth_config (tokenAccessType, scopeParameterName, tokenResponsePath)."""

    @pytest.mark.asyncio
    async def test_auth_config_passthrough_fields(self) -> None:
        from app.api.routes.toolsets import _build_oauth_config

        mock_registry = MagicMock()
        mock_oauth = MagicMock()
        mock_oauth.redirect_uri = "callback"
        mock_oauth.authorize_url = "https://auth.example.com/authorize"
        mock_oauth.token_url = "https://auth.example.com/token"
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = ["read"]
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = None
        mock_oauth.token_access_type = None
        mock_oauth.scope_parameter_name = "scope"
        mock_oauth.token_response_path = None
        mock_registry.get_toolset_oauth_config.return_value = mock_oauth

        auth_config = {
            "clientId": "cid",
            "clientSecret": "csec",
            "tokenAccessType": "offline",
            "scopeParameterName": "scp",
            "tokenResponsePath": "data.token",
            "additionalParams": {"prompt": "consent"},
        }

        with patch("app.api.routes.toolsets._get_oauth_config_from_registry", return_value=mock_oauth):
            result = await _build_oauth_config(auth_config, "google", mock_registry, "http://localhost:3000")

        assert result["tokenAccessType"] == "offline"
        assert result["scopeParameterName"] == "scp"
        assert result["tokenResponsePath"] == "data.token"
        assert result["additionalParams"] == {"prompt": "consent"}


class TestCreateOrUpdateOauthConfigNoExistingConfig:
    """Cover line 906 (missing 'config' key in existing OAuth config)."""

    @pytest.mark.asyncio
    async def test_update_creates_config_key_if_missing(self) -> None:
        from app.api.routes.toolsets import _create_or_update_toolset_oauth_config
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=[{
            "_id": "oc-1", "orgId": "o1",
            # Note: no "config" key
        }])
        bridge_cas(cs)
        cs.set_config = AsyncMock()

        registry = MagicMock()
        mock_oauth = MagicMock()
        mock_oauth.redirect_uri = "callback"
        mock_oauth.authorize_url = "https://auth.example.com/authorize"
        mock_oauth.token_url = "https://auth.example.com/token"
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = ["read"]
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = None
        mock_oauth.token_access_type = None
        mock_oauth.scope_parameter_name = "scope"
        mock_oauth.token_response_path = None

        with patch("app.api.routes.toolsets._get_oauth_config_from_registry", return_value=mock_oauth):
            result = await _create_or_update_toolset_oauth_config(
                toolset_type="jira",
                auth_config={"type": "OAUTH", "clientId": "cid", "clientSecret": "csec"},
                instance_name="My Jira",
                user_id="u1",
                org_id="o1",
                config_service=cs,
                registry=registry,
                base_url="http://localhost:3000",
                oauth_config_id="oc-1",
            )
        assert result == "oc-1"
        cs.set_config.assert_called_once()


class TestCreateOrUpdateOauthConfigNewCreate:
    """Cover the create path in _create_or_update_toolset_oauth_config."""

    @pytest.mark.asyncio
    async def test_creates_new_config_when_no_existing_id(self) -> None:
        from app.api.routes.toolsets import _create_or_update_toolset_oauth_config
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=[])
        bridge_cas(cs)
        cs.set_config = AsyncMock()

        registry = MagicMock()
        mock_oauth = MagicMock()
        mock_oauth.redirect_uri = "callback"
        mock_oauth.authorize_url = "https://auth.example.com/authorize"
        mock_oauth.token_url = "https://auth.example.com/token"
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = ["read"]
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = None
        mock_oauth.token_access_type = None
        mock_oauth.scope_parameter_name = "scope"
        mock_oauth.token_response_path = None

        with patch("app.api.routes.toolsets._get_oauth_config_from_registry", return_value=mock_oauth):
            result = await _create_or_update_toolset_oauth_config(
                toolset_type="jira",
                auth_config={"type": "OAUTH", "clientId": "cid", "clientSecret": "csec"},
                instance_name="My Jira",
                user_id="u1",
                org_id="o1",
                config_service=cs,
                registry=registry,
                base_url="http://localhost:3000",
            )
        assert result is not None
        cs.set_config.assert_called_once()

    @pytest.mark.asyncio
    async def test_create_exception_raises_500(self) -> None:
        from app.api.routes.toolsets import _create_or_update_toolset_oauth_config
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=[])
        bridge_cas(cs)
        cs.set_config = AsyncMock(side_effect=Exception("etcd down"))

        registry = MagicMock()
        mock_oauth = MagicMock()
        mock_oauth.redirect_uri = "callback"
        mock_oauth.authorize_url = "https://auth.example.com/authorize"
        mock_oauth.token_url = "https://auth.example.com/token"
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = ["read"]
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = None
        mock_oauth.token_access_type = None
        mock_oauth.scope_parameter_name = "scope"
        mock_oauth.token_response_path = None

        with patch("app.api.routes.toolsets._get_oauth_config_from_registry", return_value=mock_oauth), \
             pytest.raises(HTTPException) as exc:
            await _create_or_update_toolset_oauth_config(
                toolset_type="jira",
                auth_config={"type": "OAUTH", "clientId": "cid", "clientSecret": "csec"},
                instance_name="My Jira",
                user_id="u1",
                org_id="o1",
                config_service=cs,
                registry=registry,
                base_url="http://localhost:3000",
            )
        assert_oauth_app_save_failed(exc)


class TestPrepareToolsetAuthConfigFallback:
    """Cover lines 700-707 in _prepare_toolset_auth_config (fallback endpoint resolution)."""

    @pytest.mark.asyncio
    async def test_no_base_url_fallback_to_config_service(self) -> None:
        from app.api.routes.toolsets import _prepare_toolset_auth_config

        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value={"frontend": {"publicEndpoint": "https://app.example.com"}})
        bridge_cas(cs)

        registry = MagicMock()
        mock_oauth = MagicMock()
        mock_oauth.redirect_uri = "api/v1/callback"
        mock_oauth.authorize_url = "https://auth.example.com/authorize"
        mock_oauth.token_url = "https://auth.example.com/token"
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = ["read"]
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = None
        mock_oauth.token_access_type = None
        mock_oauth.scope_parameter_name = "scope"
        mock_oauth.token_response_path = None

        with patch("app.api.routes.toolsets._get_oauth_config_from_registry", return_value=mock_oauth):
            result = await _prepare_toolset_auth_config(
                {"type": "OAUTH", "clientId": "cid", "clientSecret": "csec"},
                "google", registry, cs
            )
        assert "https://app.example.com" in result["redirectUri"]

    @pytest.mark.asyncio
    async def test_no_base_url_config_service_fails(self) -> None:
        from app.api.routes.toolsets import _prepare_toolset_auth_config

        cs = AsyncMock()
        cs.get_config = AsyncMock(side_effect=Exception("fail"))
        bridge_cas(cs)

        registry = MagicMock()
        mock_oauth = MagicMock()
        mock_oauth.redirect_uri = "api/v1/callback"
        mock_oauth.authorize_url = "https://auth.example.com/authorize"
        mock_oauth.token_url = "https://auth.example.com/token"
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = ["read"]
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = None
        mock_oauth.token_access_type = None
        mock_oauth.scope_parameter_name = "scope"
        mock_oauth.token_response_path = None

        with patch("app.api.routes.toolsets._get_oauth_config_from_registry", return_value=mock_oauth):
            result = await _prepare_toolset_auth_config(
                {"type": "OAUTH", "clientId": "cid", "clientSecret": "csec"},
                "google", registry, cs
            )
        assert "localhost:3001" in result["redirectUri"]

    @pytest.mark.asyncio
    async def test_non_oauth_passthrough(self) -> None:
        from app.api.routes.toolsets import _prepare_toolset_auth_config
        cs = AsyncMock()
        registry = MagicMock()
        result = await _prepare_toolset_auth_config({"type": "API_TOKEN"}, "jira", registry, cs)
        assert result["type"] == "API_TOKEN"


class TestPrepareToolsetAuthConfigExtraFields:
    """Cover lines 728-735 in _prepare_toolset_auth_config (extra optional fields from oauth_config)."""

    @pytest.mark.asyncio
    async def test_additional_params_and_token_fields(self) -> None:
        from app.api.routes.toolsets import _prepare_toolset_auth_config
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value={})
        bridge_cas(cs)

        registry = MagicMock()
        mock_oauth = MagicMock()
        mock_oauth.redirect_uri = "callback"
        mock_oauth.authorize_url = "https://auth.example.com/authorize"
        mock_oauth.token_url = "https://auth.example.com/token"
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = ["read"]
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = {"prompt": "consent"}
        mock_oauth.token_access_type = "offline"
        mock_oauth.scope_parameter_name = "scp"
        mock_oauth.token_response_path = "data.token"

        with patch("app.api.routes.toolsets._get_oauth_config_from_registry", return_value=mock_oauth):
            result = await _prepare_toolset_auth_config(
                {"type": "OAUTH", "clientId": "cid", "clientSecret": "csec"},
                "google", registry, cs, base_url="http://localhost:3000"
            )
        assert result["additionalParams"] == {"prompt": "consent"}
        assert result["tokenAccessType"] == "offline"
        assert result["scopeParameterName"] == "scp"
        assert result["tokenResponsePath"] == "data.token"


class TestHasOauthCredentials:
    """Cover _has_oauth_credentials function (line 1069 area)."""

    def test_has_credentials(self) -> None:
        from app.api.routes.toolsets import _has_oauth_credentials
        assert _has_oauth_credentials({"clientId": "x", "clientSecret": "y"})

    def test_no_credentials(self) -> None:
        from app.api.routes.toolsets import _has_oauth_credentials
        assert not _has_oauth_credentials({"type": "OAUTH"})

    def test_infrastructure_only_fields(self) -> None:
        from app.api.routes.toolsets import _has_oauth_credentials
        assert not _has_oauth_credentials({
            "type": "OAUTH", "redirectUri": "http://x", "scopes": "read",
            "authorizeUrl": "http://a", "tokenUrl": "http://t"
        })


class TestCheckInstanceNameConflict:
    """Cover _check_instance_name_conflict."""

    def test_no_conflict(self) -> None:
        from app.api.routes.toolsets import _check_instance_name_conflict
        instances = [{"instanceName": "Jira", "orgId": "o1", "toolsetType": "jira", "_id": "i1"}]
        assert not _check_instance_name_conflict(instances, "Slack", "o1", "slack")

    def test_conflict(self) -> None:
        from app.api.routes.toolsets import _check_instance_name_conflict
        instances = [{"instanceName": "Jira", "orgId": "o1", "toolsetType": "jira", "_id": "i1"}]
        assert _check_instance_name_conflict(instances, "Jira", "o1", "jira")

    def test_conflict_with_exclude_id(self) -> None:
        from app.api.routes.toolsets import _check_instance_name_conflict
        instances = [{"instanceName": "Jira", "orgId": "o1", "toolsetType": "jira", "_id": "i1"}]
        assert not _check_instance_name_conflict(instances, "Jira", "o1", "jira", exclude_id="i1")


class TestCheckOauthNameConflict:
    """Cover _check_oauth_name_conflict."""

    def test_no_conflict(self) -> None:
        from app.api.routes.toolsets import _check_oauth_name_conflict
        configs = [{"oauthInstanceName": "My App", "orgId": "o1"}]
        assert not _check_oauth_name_conflict(configs, "Other App", "o1")

    def test_conflict(self) -> None:
        from app.api.routes.toolsets import _check_oauth_name_conflict
        configs = [{"oauthInstanceName": "My App", "orgId": "o1"}]
        assert _check_oauth_name_conflict(configs, "My App", "o1")


class TestEncodeDecodeState:
    """Cover _encode_state_with_instance and _decode_state_with_instance."""

    def test_roundtrip(self) -> None:
        from app.api.routes.toolsets import (
            _decode_state_with_instance,
            _encode_state_with_instance,
        )
        encoded = _encode_state_with_instance("orig-state", "inst-1", "user-1")
        decoded = _decode_state_with_instance(encoded)
        assert decoded["state"] == "orig-state"
        assert decoded["instance_id"] == "inst-1"
        assert decoded["user_id"] == "user-1"

    def test_decode_invalid_base64(self) -> None:
        from app.api.routes.toolsets import _decode_state_with_instance
        with pytest.raises(Exception):
            _decode_state_with_instance("not-valid-json-base64!!!")


class TestDeauthAllInstanceUsersWithExceptions:
    """Cover deauth edge cases with set_config exceptions."""

    @pytest.mark.asyncio
    async def test_deauth_sets_false_on_valid_auth(self) -> None:
        from app.api.routes.toolsets import _deauth_all_instance_users
        cs = AsyncMock()
        cs.list_keys_in_directory = AsyncMock(return_value=["/services/toolsets/inst-1/user-1"])
        cs.get_config = AsyncMock(return_value={"isAuthenticated": True})
        bridge_cas(cs)
        cs.set_config = AsyncMock()
        result = await _deauth_all_instance_users("inst-1", cs)
        assert result == 1
        # Verify auth was set to False
        cs.set_config.assert_called_once()

    @pytest.mark.asyncio
    async def test_deauth_skips_none_auth(self) -> None:
        """When get_config returns None, _deauth_one returns early."""
        from app.api.routes.toolsets import _deauth_all_instance_users
        cs = AsyncMock()
        cs.list_keys_in_directory = AsyncMock(return_value=["/services/toolsets/inst-1/user-1"])
        cs.get_config = AsyncMock(return_value=None)
        bridge_cas(cs)
        cs.set_config = AsyncMock()
        result = await _deauth_all_instance_users("inst-1", cs)
        # Still returns len(user_keys)=1 but set_config should not be called
        assert result == 1
        cs.set_config.assert_not_called()

    @pytest.mark.asyncio
    async def test_deauth_handles_get_config_exception(self) -> None:
        from app.api.routes.toolsets import _deauth_all_instance_users
        cs = AsyncMock()
        cs.list_keys_in_directory = AsyncMock(return_value=["/services/toolsets/inst-1/user-1"])
        cs.get_config = AsyncMock(side_effect=Exception("read fail"))
        bridge_cas(cs)
        result = await _deauth_all_instance_users("inst-1", cs)
        # Returns 1 since user_keys has 1 entry, but the exception is caught
        assert result == 1


class TestApplyTenantToMicrosoftOauthUrl:
    """Cover _apply_tenant_to_microsoft_oauth_url."""

    def test_replaces_common(self) -> None:
        from app.api.routes.toolsets import _apply_tenant_to_microsoft_oauth_url
        url = "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"
        result = _apply_tenant_to_microsoft_oauth_url(url, "my-tenant-id")
        assert "my-tenant-id" in result
        assert "common" not in result

    def test_no_tenant_returns_original(self) -> None:
        from app.api.routes.toolsets import _apply_tenant_to_microsoft_oauth_url
        url = "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"
        result = _apply_tenant_to_microsoft_oauth_url(url, "")
        assert result == url

    def test_non_microsoft_url(self) -> None:
        from app.api.routes.toolsets import _apply_tenant_to_microsoft_oauth_url
        url = "https://accounts.google.com/o/oauth2/auth"
        result = _apply_tenant_to_microsoft_oauth_url(url, "tenant-1")
        assert result == url


class TestGetUserContext:
    """Cover _get_user_context."""

    def test_extracts_context_from_state(self) -> None:
        from app.api.routes.toolsets import _get_user_context
        request = MagicMock()
        request.state.user = {"userId": "u1", "orgId": "o1"}
        request.headers = {}
        result = _get_user_context(request)
        assert result["user_id"] == "u1"
        assert result["org_id"] == "o1"

    def test_headers_are_ignored(self) -> None:
        from app.api.routes.toolsets import _get_user_context
        request = MagicMock()
        request.state.user = {}
        request.headers = {"X-User-Id": "u2", "X-Organization-Id": "o2"}
        with pytest.raises(HTTPException) as exc:
            _get_user_context(request)
        assert exc.value.status_code == 401

    def test_missing_user_id_raises(self) -> None:
        from app.api.routes.toolsets import _get_user_context
        request = MagicMock()
        request.state.user = {}
        request.headers = {}
        with pytest.raises(HTTPException) as exc:
            _get_user_context(request)
        assert exc.value.status_code == 401


class TestFormatToolsetData:
    """Cover _format_toolset_data."""

    def test_basic_format(self) -> None:
        from app.api.routes.toolsets import _format_toolset_data
        metadata = {
            "name": "jira",
            "display_name": "Jira",
            "description": "Issue tracker",
            "category": "project",
            "group": "atlassian",
            "supported_auth_types": ["OAUTH"],
            "tools": [{"name": "create_issue", "description": "Creates an issue"}],
        }
        result = _format_toolset_data("jira", metadata, include_tools=True)
        assert result["name"] == "jira"
        assert result["displayName"] == "Jira"
        assert len(result["tools"]) == 1

    def test_no_tools(self) -> None:
        from app.api.routes.toolsets import _format_toolset_data
        metadata = {
            "name": "test",
            "display_name": "Test",
            "description": "desc",
            "category": "app",
            "group": "",
            "supported_auth_types": [],
            "tools": [],
        }
        result = _format_toolset_data("test", metadata, include_tools=False)
        assert result["toolCount"] == 0


class TestGetRegistry:
    """Cover _get_registry."""

    def test_returns_registry(self) -> None:
        from app.api.routes.toolsets import _get_registry
        request = MagicMock()
        mock_reg = MagicMock()
        request.app.state.toolset_registry = mock_reg
        result = _get_registry(request)
        assert result is mock_reg

    def test_missing_registry(self) -> None:
        from app.api.routes.toolsets import _get_registry
        request = MagicMock()
        request.app.state = MagicMock(spec=[])
        with pytest.raises(HTTPException):
            _get_registry(request)


class TestGetToolsetMetadata:
    """Cover _get_toolset_metadata."""

    def test_found(self) -> None:
        from app.api.routes.toolsets import _get_toolset_metadata
        registry = MagicMock()
        registry.get_toolset_metadata.return_value = {"name": "jira"}
        result = _get_toolset_metadata(registry, "jira")
        assert result["name"] == "jira"

    def test_not_found(self) -> None:
        from app.api.routes.toolsets import _get_toolset_metadata
        registry = MagicMock()
        registry.get_toolset_metadata.return_value = None
        with pytest.raises(HTTPException) as exc:
            _get_toolset_metadata(registry, "nonexistent")
        assert exc.value.status_code == 404


class TestGetOauthConfigFromRegistry:
    """Cover _get_oauth_config_from_registry."""

    def test_found(self) -> None:
        from app.api.routes.toolsets import _get_oauth_config_from_registry
        registry = MagicMock()
        mock_cfg = MagicMock()
        mock_cfg.authorize_url = "https://auth.example.com"
        mock_cfg.token_url = "https://token.example.com"
        metadata = {"config": {"_oauth_configs": {"OAUTH": mock_cfg}}, "supported_auth_types": ["OAUTH"]}
        registry.get_toolset_metadata.return_value = metadata
        result = _get_oauth_config_from_registry("jira", registry)
        assert result is mock_cfg

    def test_no_metadata(self) -> None:
        from app.api.routes.toolsets import (
            ToolsetNotFoundError,
            _get_oauth_config_from_registry,
        )
        registry = MagicMock()
        registry.get_toolset_metadata.return_value = None
        with pytest.raises(ToolsetNotFoundError):
            _get_oauth_config_from_registry("jira", registry)

    def test_no_oauth_config_in_metadata(self) -> None:
        from app.api.routes.toolsets import (
            OAuthConfigError,
            _get_oauth_config_from_registry,
        )
        registry = MagicMock()
        registry.get_toolset_metadata.return_value = {"config": {"_oauth_configs": {}}, "supported_auth_types": ["API_TOKEN"]}
        with pytest.raises(OAuthConfigError, match="does not support OAuth"):
            _get_oauth_config_from_registry("jira", registry)


class TestHasOauthCredentialsEdgeCases:
    """Cover lines 402-414 edge cases."""

    def test_none_config(self) -> None:
        from app.api.routes.toolsets import _has_oauth_credentials
        assert not _has_oauth_credentials(None)

    def test_non_dict_config(self) -> None:
        from app.api.routes.toolsets import _has_oauth_credentials
        assert not _has_oauth_credentials("not a dict")

    def test_non_string_non_empty_value(self) -> None:
        from app.api.routes.toolsets import _has_oauth_credentials
        assert _has_oauth_credentials({"apiKey": 12345})

    def test_list_value(self) -> None:
        from app.api.routes.toolsets import _has_oauth_credentials
        assert _has_oauth_credentials({"roles": ["admin"]})


class TestGetToolsetMetadataEdgeCases:
    """Cover lines 519-530."""

    def test_empty_toolset_type(self) -> None:
        from app.api.routes.toolsets import _get_toolset_metadata
        registry = MagicMock()
        with pytest.raises(HTTPException) as exc:
            _get_toolset_metadata(registry, "")
        assert exc.value.status_code == 400

    def test_internal_toolset(self) -> None:
        from app.api.routes.toolsets import ToolsetNotFoundError, _get_toolset_metadata
        registry = MagicMock()
        registry.get_toolset_metadata.return_value = {"name": "internal", "isInternal": True}
        with pytest.raises(ToolsetNotFoundError):
            _get_toolset_metadata(registry, "internal")


class TestGetGraphProvider:
    """Cover _get_graph_provider."""

    def test_returns_provider(self) -> None:
        from app.api.routes.toolsets import _get_graph_provider
        request = MagicMock()
        provider = MagicMock()
        request.app.state.graph_provider = provider
        result = _get_graph_provider(request)
        assert result is provider

    def test_missing_provider(self) -> None:
        from app.api.routes.toolsets import _get_graph_provider
        request = MagicMock()
        request.app.state = MagicMock(spec=[])
        with pytest.raises(HTTPException):
            _get_graph_provider(request)


class TestCheckInstanceNameConflictDifferentTypes:
    """Cover line 979-980 (different toolset type check)."""

    def test_same_name_different_type_no_conflict(self) -> None:
        from app.api.routes.toolsets import _check_instance_name_conflict
        instances = [{"instanceName": "My App", "orgId": "o1", "toolsetType": "jira", "_id": "i1"}]
        assert not _check_instance_name_conflict(instances, "My App", "o1", "slack")

    def test_same_name_different_org_no_conflict(self) -> None:
        from app.api.routes.toolsets import _check_instance_name_conflict
        instances = [{"instanceName": "My App", "orgId": "o2", "toolsetType": "jira", "_id": "i1"}]
        assert not _check_instance_name_conflict(instances, "My App", "o1", "jira")


class TestCheckOauthNameConflictWithExcludeId:
    """Cover exclude_id path in _check_oauth_name_conflict."""

    def test_exclude_self(self) -> None:
        from app.api.routes.toolsets import _check_oauth_name_conflict
        configs = [{"oauthInstanceName": "App", "orgId": "o1", "_id": "c1"}]
        assert not _check_oauth_name_conflict(configs, "App", "o1", exclude_id="c1")

    def test_different_org_no_conflict(self) -> None:
        from app.api.routes.toolsets import _check_oauth_name_conflict
        configs = [{"oauthInstanceName": "App", "orgId": "o2", "_id": "c1"}]
        assert not _check_oauth_name_conflict(configs, "App", "o1")


class TestGetOauthConfigByIdEdge:
    """Cover edge cases for _get_oauth_config_by_id."""

    @pytest.mark.asyncio
    async def test_exception_is_raised_not_read_as_missing(self) -> None:
        from app.api.routes.toolsets import _get_oauth_config_by_id
        cs = AsyncMock()
        cs.get_config = AsyncMock(side_effect=Exception("fail"))
        bridge_cas(cs)
        with pytest.raises(Exception, match="fail"):  # not "no such app"
            await _get_oauth_config_by_id("jira", "c1", "o1", cs)


class TestCreateOrUpdateOauthConfigUpdateNotFoundFallsThrough:
    """Cover the case where update config_id not found creates new."""

    @pytest.mark.asyncio
    async def test_oauth_config_not_found_creates_new(self) -> None:
        from app.api.routes.toolsets import _create_or_update_toolset_oauth_config
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=[{"_id": "other-id", "orgId": "o1", "config": {}}])
        bridge_cas(cs)
        cs.set_config = AsyncMock()

        registry = MagicMock()
        mock_oauth = MagicMock()
        mock_oauth.redirect_uri = "callback"
        mock_oauth.authorize_url = "https://auth.example.com/authorize"
        mock_oauth.token_url = "https://auth.example.com/token"
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = ["read"]
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = None
        mock_oauth.token_access_type = None
        mock_oauth.scope_parameter_name = "scope"
        mock_oauth.token_response_path = None

        with patch("app.api.routes.toolsets._get_oauth_config_from_registry", return_value=mock_oauth):
            result = await _create_or_update_toolset_oauth_config(
                toolset_type="jira",
                auth_config={"type": "OAUTH", "clientId": "cid", "clientSecret": "csec"},
                instance_name="My Jira",
                user_id="u1",
                org_id="o1",
                config_service=cs,
                registry=registry,
                base_url="http://localhost:3000",
                oauth_config_id="missing-id",
            )
        # Should have fallen through to create a new config
        assert result is not None


class TestBuildOAuthConfigFallbacks:
    """Cover lines in _build_oauth_config for fallback oauth config fields."""

    @pytest.mark.asyncio
    async def test_fallback_to_registry_fields(self) -> None:
        from app.api.routes.toolsets import _build_oauth_config

        mock_oauth = MagicMock()
        mock_oauth.redirect_uri = "callback"
        mock_oauth.authorize_url = "https://auth.example.com/authorize"
        mock_oauth.token_url = "https://auth.example.com/token"
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = ["read"]
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = {"prompt": "consent"}
        mock_oauth.token_access_type = "offline"
        mock_oauth.scope_parameter_name = "scp"
        mock_oauth.token_response_path = "data.token"

        registry = MagicMock()
        auth_config = {"clientId": "cid", "clientSecret": "csec"}

        with patch("app.api.routes.toolsets._get_oauth_config_from_registry", return_value=mock_oauth):
            result = await _build_oauth_config(auth_config, "google", registry, "http://localhost:3000")

        # These should come from the registry OAuth config since not in auth_config
        assert result["additionalParams"] == {"prompt": "consent"}
        assert result["tokenAccessType"] == "offline"
        assert result["scopeParameterName"] == "scp"
        assert result["tokenResponsePath"] == "data.token"

    @pytest.mark.asyncio
    async def test_missing_client_credentials_raises(self) -> None:
        from app.api.routes.toolsets import InvalidAuthConfigError, _build_oauth_config
        registry = MagicMock()
        with pytest.raises(InvalidAuthConfigError):
            await _build_oauth_config({"clientId": "", "clientSecret": ""}, "google", registry)

    @pytest.mark.asyncio
    async def test_tenant_id_substitution(self) -> None:
        from app.api.routes.toolsets import _build_oauth_config

        mock_oauth = MagicMock()
        mock_oauth.redirect_uri = "callback"
        mock_oauth.authorize_url = "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"
        mock_oauth.token_url = "https://login.microsoftonline.com/common/oauth2/v2.0/token"
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = ["read"]
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = None
        mock_oauth.token_access_type = None
        mock_oauth.scope_parameter_name = "scope"
        mock_oauth.token_response_path = None

        registry = MagicMock()
        auth_config = {"clientId": "cid", "clientSecret": "csec", "tenantId": "my-tenant"}

        with patch("app.api.routes.toolsets._get_oauth_config_from_registry", return_value=mock_oauth):
            result = await _build_oauth_config(auth_config, "microsoft", registry, "http://localhost:3000")

        assert "my-tenant" in result["authorizeUrl"]
        assert "my-tenant" in result["tokenUrl"]
        assert result["tenantId"] == "my-tenant"

    @pytest.mark.asyncio
    async def test_no_base_url_uses_default(self) -> None:
        from app.api.routes.toolsets import _build_oauth_config

        mock_oauth = MagicMock()
        mock_oauth.redirect_uri = "callback"
        mock_oauth.authorize_url = "https://auth.example.com/authorize"
        mock_oauth.token_url = "https://auth.example.com/token"
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = ["read"]
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = None
        mock_oauth.token_access_type = None
        mock_oauth.scope_parameter_name = "scope"
        mock_oauth.token_response_path = None

        registry = MagicMock()
        auth_config = {"clientId": "cid", "clientSecret": "csec"}

        with patch("app.api.routes.toolsets._get_oauth_config_from_registry", return_value=mock_oauth):
            result = await _build_oauth_config(auth_config, "google", registry)

        assert "localhost:3001" in result["redirectUri"]


class TestBuildOAuthConfigTokenAccessTypeInAdditionalParams:
    """Cover line 801: token_access_type skipped when access_type already in additionalParams."""

    @pytest.mark.asyncio
    async def test_token_access_type_skipped_when_in_additional_params(self) -> None:
        from app.api.routes.toolsets import _build_oauth_config

        mock_oauth = MagicMock()
        mock_oauth.redirect_uri = "callback"
        mock_oauth.authorize_url = "https://auth.example.com/authorize"
        mock_oauth.token_url = "https://auth.example.com/token"
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = ["read"]
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = None
        mock_oauth.token_access_type = "offline"
        mock_oauth.scope_parameter_name = "scope"
        mock_oauth.token_response_path = None

        registry = MagicMock()
        auth_config = {
            "clientId": "cid", "clientSecret": "csec",
            "additionalParams": {"access_type": "offline"},
        }

        with patch("app.api.routes.toolsets._get_oauth_config_from_registry", return_value=mock_oauth):
            result = await _build_oauth_config(auth_config, "google", registry, "http://localhost:3000")

        # tokenAccessType should NOT be set when access_type is already in additionalParams
        assert "tokenAccessType" not in result


class TestGetInstancesPath:
    """Cover _get_instances_path."""

    def test_returns_path(self) -> None:
        from app.api.routes.toolsets import _get_instances_path
        result = _get_instances_path("org-1")
        assert "/services/toolset-instances" in result


class TestGetOauthCredentialsInvalidConfigData:
    """Cover line 231-235 (empty config data)."""

    @pytest.mark.asyncio
    async def test_invalid_config_data(self) -> None:
        from app.api.routes.toolset_resolvers import get_oauth_credentials_for_toolset
        cs = AsyncMock()

        async def mock_get_config(path, default=None, use_cache=True):
            if "oauths/toolsets" in path:
                return [{"_id": "cfg-1", "config": None}]
            return default

        cs.get_config = mock_get_config
        bridge_cas(cs)
        config = {"toolsetType": "jira", "oauthConfigId": "cfg-1"}
        with pytest.raises(ValueError, match="invalid or empty"):
            await get_oauth_credentials_for_toolset(config, cs)

    @pytest.mark.asyncio
    async def test_missing_client_secret_in_config(self) -> None:
        from app.api.routes.toolset_resolvers import get_oauth_credentials_for_toolset
        cs = AsyncMock()

        async def mock_get_config(path, default=None, use_cache=True):
            if "oauths/toolsets" in path:
                return [{"_id": "cfg-1", "config": {"clientId": "cid"}}]
            return default

        cs.get_config = mock_get_config
        bridge_cas(cs)
        config = {"toolsetType": "jira", "oauthConfigId": "cfg-1"}
        with pytest.raises(ValueError, match="missing clientId or clientSecret"):
            await get_oauth_credentials_for_toolset(config, cs)

    @pytest.mark.asyncio
    async def test_deleted_oauth_config(self) -> None:
        from app.api.routes.toolset_resolvers import get_oauth_credentials_for_toolset
        cs = AsyncMock()

        async def mock_get_config(path, default=None, use_cache=True):
            if "oauths/toolsets" in path:
                return [{"_id": "different-id", "config": {"clientId": "cid", "clientSecret": "csec"}}]
            return default

        cs.get_config = mock_get_config
        bridge_cas(cs)
        config = {"toolsetType": "jira", "oauthConfigId": "missing-cfg"}
        with pytest.raises(ValueError, match="not found"):
            await get_oauth_credentials_for_toolset(config, cs)


# ---------------------------------------------------------------------------
# Route handler tests (testing directly with mocked dependencies)
# ---------------------------------------------------------------------------

def _make_request(user_id="u1", org_id="o1", body_dict=None, headers=None):
    """Helper to create a mock FastAPI request."""
    req = MagicMock()
    req.state.user = {"userId": user_id, "orgId": org_id}
    req.headers = headers or {"authorization": "Bearer test"}
    if body_dict is not None:
        req.body = AsyncMock(return_value=json.dumps(body_dict).encode())
    else:
        req.body = AsyncMock(return_value=b'{}')
    return req


def _make_registry(toolset_type="jira", supported_auth=None, oauth_cfg=None, tools=None, internal=False):
    """Helper to create a mock toolset registry."""
    if supported_auth is None:
        supported_auth = ["API_TOKEN"]
    if tools is None:
        tools = []
    registry = MagicMock()
    metadata = {
        "name": toolset_type,
        "display_name": toolset_type.title(),
        "description": f"{toolset_type} tools",
        "category": "app",
        "group": "",
        "supported_auth_types": supported_auth,
        "tools": tools,
        "isInternal": internal,
    }
    registry.get_toolset_metadata.return_value = metadata
    registry.list_toolsets.return_value = [toolset_type]
    if oauth_cfg:
        registry.get_toolset_oauth_config.return_value = oauth_cfg
    return registry


class TestCreateToolsetInstanceRoute:
    """Cover create_toolset_instance handler (lines 1197-1395)."""

    @pytest.mark.asyncio
    async def test_create_instance_api_token(self) -> None:
        from app.api.routes.toolsets import create_toolset_instance
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=[])
        bridge_cas(cs)
        cs.set_config = AsyncMock()

        req = _make_request(body_dict={
            "instanceName": "My Jira",
            "toolsetType": "jira",
            "authType": "API_TOKEN",
        })
        registry = _make_registry("jira", ["API_TOKEN"])
        req.app.state.toolset_registry = registry

        with patch("app.api.routes.toolsets._check_user_is_admin", return_value=True), \
             patch("app.api.routes.toolsets._load_instances_for_mutation", return_value=[]):
            result = await create_toolset_instance(req, cs)

        assert result["status"] == "success"
        assert result["instance"]["instanceName"] == "My Jira"

    @pytest.mark.asyncio
    async def test_create_instance_oauth_no_base_url_resolves_from_config(self) -> None:
        """Cover lines 1260-1273 (resolve base_url from config service)."""
        from app.api.routes.toolsets import create_toolset_instance
        cs = AsyncMock()

        async def mock_get(path, default=None, use_cache=True, **_kwargs):
            if "endpoints" in path:
                return {"frontend": {"publicEndpoint": "https://app.example.com"}}
            return default or []

        cs.get_config = mock_get
        bridge_cas(cs)
        cs.set_config = AsyncMock()

        req = _make_request(body_dict={
            "instanceName": "My Google",
            "toolsetType": "google",
            "authType": "OAUTH",
            "authConfig": {"clientId": "cid", "clientSecret": "csec"},
        })
        mock_oauth = MagicMock()
        mock_oauth.redirect_uri = "callback"
        mock_oauth.authorize_url = "https://auth.example.com/authorize"
        mock_oauth.token_url = "https://auth.example.com/token"
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = ["read"]
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = None
        mock_oauth.token_access_type = None
        mock_oauth.scope_parameter_name = "scope"
        mock_oauth.token_response_path = None

        registry = _make_registry("google", ["OAUTH"])
        req.app.state.toolset_registry = registry

        with patch("app.api.routes.toolsets._check_user_is_admin", return_value=True), \
             patch("app.api.routes.toolsets._load_instances_for_mutation", return_value=[]), \
             patch("app.api.routes.toolsets._get_oauth_config_from_registry", return_value=mock_oauth):
            result = await create_toolset_instance(req, cs)

        assert result["status"] == "success"

    @pytest.mark.asyncio
    async def test_create_instance_oauth_no_credentials_logs_warning(self) -> None:
        """Cover lines 1330-1335 (no OAuth credentials provided)."""
        from app.api.routes.toolsets import create_toolset_instance
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=[])
        bridge_cas(cs)
        cs.set_config = AsyncMock()

        req = _make_request(body_dict={
            "instanceName": "My Google",
            "toolsetType": "google",
            "authType": "OAUTH",
            "baseUrl": "http://localhost:3000",
            "authConfig": {},
        })
        registry = _make_registry("google", ["OAUTH"])
        req.app.state.toolset_registry = registry

        with patch("app.api.routes.toolsets._check_user_is_admin", return_value=True), \
             patch("app.api.routes.toolsets._load_instances_for_mutation", return_value=[]):
            result = await create_toolset_instance(req, cs)

        assert result["status"] == "success"

    @pytest.mark.asyncio
    async def test_create_instance_oauth_existing_config_id(self) -> None:
        """Cover line 1280 (use existing OAuth config by ID)."""
        from app.api.routes.toolsets import create_toolset_instance
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=[{"_id": "oc-1", "orgId": "o1", "config": {}}])
        bridge_cas(cs)
        cs.set_config = AsyncMock()

        req = _make_request(body_dict={
            "instanceName": "My Google",
            "toolsetType": "google",
            "authType": "OAUTH",
            "baseUrl": "http://localhost:3000",
            "oauthConfigId": "oc-1",
        })
        registry = _make_registry("google", ["OAUTH"])
        req.app.state.toolset_registry = registry

        with patch("app.api.routes.toolsets._check_user_is_admin", return_value=True), \
             patch("app.api.routes.toolsets._load_instances_for_mutation", return_value=[]), \
             patch("app.api.routes.toolsets._get_oauth_config_by_id", return_value={"_id": "oc-1"}):
            result = await create_toolset_instance(req, cs)

        assert result["status"] == "success"

    @pytest.mark.asyncio
    async def test_create_instance_oauth_missing_config_id_raises(self) -> None:
        """Cover line 1280 (referenced OAuth config not found)."""
        from app.api.routes.toolsets import create_toolset_instance
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=[])
        bridge_cas(cs)
        cs.set_config = AsyncMock()

        req = _make_request(body_dict={
            "instanceName": "My Google",
            "toolsetType": "google",
            "authType": "OAUTH",
            "baseUrl": "http://localhost:3000",
            "oauthConfigId": "missing-id",
        })
        registry = _make_registry("google", ["OAUTH"])
        req.app.state.toolset_registry = registry

        with patch("app.api.routes.toolsets._check_user_is_admin", return_value=True), \
             patch("app.api.routes.toolsets._load_instances_for_mutation", return_value=[]), \
             patch("app.api.routes.toolsets._get_oauth_config_by_id", return_value=None):
            with pytest.raises(HTTPException) as exc:
                await create_toolset_instance(req, cs)
            assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_create_instance_oauth_name_conflict(self) -> None:
        """Cover line 1295 (OAuth config name conflict)."""
        from app.api.routes.toolsets import create_toolset_instance
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=[])
        bridge_cas(cs)
        cs.set_config = AsyncMock()

        req = _make_request(body_dict={
            "instanceName": "My Google",
            "toolsetType": "google",
            "authType": "OAUTH",
            "baseUrl": "http://localhost:3000",
            "authConfig": {"clientId": "cid", "clientSecret": "csec"},
        })
        registry = _make_registry("google", ["OAUTH"])
        req.app.state.toolset_registry = registry

        with patch("app.api.routes.toolsets._check_user_is_admin", return_value=True), \
             patch("app.api.routes.toolsets._load_instances_for_mutation", return_value=[]), \
             patch("app.api.routes.toolsets._get_oauth_configs_for_type", return_value=[{"oauthInstanceName": "My Google", "orgId": "o1"}]), \
             patch("app.api.routes.toolsets._check_oauth_name_conflict", return_value=True):
            with pytest.raises(HTTPException) as exc:
                await create_toolset_instance(req, cs)
            assert exc.value.status_code == 409

    @pytest.mark.asyncio
    async def test_create_instance_oauth_create_config_fails(self) -> None:
        """A failed OAuth app save refuses the create rather than storing the client secret inline."""
        from app.api.routes.toolsets import create_toolset_instance
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=[])
        bridge_cas(cs)
        cs.set_config = AsyncMock()

        req = _make_request(body_dict={
            "instanceName": "My Google",
            "toolsetType": "google",
            "authType": "OAUTH",
            "baseUrl": "http://localhost:3000",
            "authConfig": {"clientId": "cid", "clientSecret": "csec"},
        })
        registry = _make_registry("google", ["OAUTH"])
        req.app.state.toolset_registry = registry

        with patch("app.api.routes.toolsets._check_user_is_admin", return_value=True), \
             patch("app.api.routes.toolsets._load_instances_for_mutation", return_value=[]), \
             patch("app.api.routes.toolsets._get_oauth_configs_for_type", return_value=[]), \
             patch("app.api.routes.toolsets._check_oauth_name_conflict", return_value=False), \
             patch("app.api.routes.toolsets._create_or_update_toolset_oauth_config",
                   side_effect=oauth_app_save_failure()), \
             pytest.raises(HTTPException) as exc:
            await create_toolset_instance(req, cs)

        assert_oauth_app_save_failed(exc)
        cs.set_config.assert_not_called()

    @pytest.mark.asyncio
    async def test_create_instance_oauth_config_no_auth_config(self) -> None:
        """Cover line 1302 (build auth_config from body fields)."""
        from app.api.routes.toolsets import create_toolset_instance
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=[])
        bridge_cas(cs)
        cs.set_config = AsyncMock()

        req = _make_request(body_dict={
            "instanceName": "My Google",
            "toolsetType": "google",
            "authType": "OAUTH",
            "baseUrl": "http://localhost:3000",
            "clientId": "cid",
            "clientSecret": "csec",
        })
        registry = _make_registry("google", ["OAUTH"])
        req.app.state.toolset_registry = registry

        with patch("app.api.routes.toolsets._check_user_is_admin", return_value=True), \
             patch("app.api.routes.toolsets._load_instances_for_mutation", return_value=[]), \
             patch("app.api.routes.toolsets._get_oauth_configs_for_type", return_value=[]), \
             patch("app.api.routes.toolsets._check_oauth_name_conflict", return_value=False), \
             patch("app.api.routes.toolsets._create_or_update_toolset_oauth_config", return_value="oc-1"):
            result = await create_toolset_instance(req, cs)

        assert result["status"] == "success"

    @pytest.mark.asyncio
    async def test_create_instance_not_admin(self) -> None:
        """A member's new instance is their own, under their key, never in the org list."""
        from app.api.routes.toolsets import create_toolset_instance
        cs = bridge_cas(AsyncMock())
        cs.list_keys_in_directory = AsyncMock(return_value=[])
        req = _make_request(body_dict={"instanceName": "x", "toolsetType": "jira", "authType": "NONE"})
        req.app.state.toolset_registry = _make_registry("jira")
        with patch("app.api.routes.toolsets._check_user_is_admin", return_value=False):
            result = await create_toolset_instance(req, cs)
        assert result["instance"]["scope"] == "personal"
        (path, _record), _ = cs.set_config.call_args
        assert path == f"/services/toolset-user-instances/o1/u1/{result['instance']['_id']}"


def _holds_the_instances(cs: Any, instances: Any) -> None:  # noqa: ANN401
    """The store answers the stored instance list (what the save's update_config reads) and None for other keys."""
    async def get_config(key: str, default: Any = None, **_: Any) -> Any:  # noqa: ANN401
        return instances() if key.endswith("/services/toolset-instances") else default

    cs.get_config = get_config


class TestUpdateToolsetInstanceRoute:
    """Cover update_toolset_instance handler (lines 1542-1670)."""

    @pytest.mark.asyncio
    async def test_rename_instance(self) -> None:
        from app.api.routes.toolsets import update_toolset_instance
        cs = AsyncMock()
        cs.set_config = AsyncMock()
        bridge_cas(cs)
        _holds_the_instances(cs, lambda: instances)

        instances = [{"_id": "i1", "orgId": "o1", "instanceName": "Old Name", "toolsetType": "jira", "authType": "API_TOKEN"}]
        req = _make_request(body_dict={"instanceName": "New Name"})
        req.app.state.toolset_registry = _make_registry("jira")

        with patch("app.api.routes.toolsets._check_user_is_admin", return_value=True), \
             patch("app.api.routes.toolsets._load_instances_for_mutation", return_value=instances):
            result = await update_toolset_instance("i1", req, cs)

        assert result["status"] == "success"
        assert result["instance"]["instanceName"] == "New Name"

    @pytest.mark.asyncio
    async def test_update_non_oauth_replaces_auth_config(self) -> None:
        """PUT authConfig for BASIC_AUTH replaces instance.auth (same as create_toolset_instance assignment)."""
        from app.api.routes.toolsets import update_toolset_instance
        cs = AsyncMock()
        cs.set_config = AsyncMock()
        bridge_cas(cs)
        _holds_the_instances(cs, lambda: instances)

        instances = [
            {
                "_id": "i1",
                "orgId": "o1",
                "instanceName": "MariaDB",
                "toolsetType": "mariadb",
                "authType": "BASIC_AUTH",
                "auth": {"host": "localhost", "port": "3306", "database": "mydb"},
            }
        ]
        req = _make_request(
            body_dict={
                "instanceName": "MariaDB2",
                "authConfig": {"host": "localhost", "port": "3306", "database": "mydb updated new"},
            }
        )
        req.app.state.toolset_registry = _make_registry("mariadb", ["BASIC_AUTH"])

        with patch("app.api.routes.toolsets._check_user_is_admin", return_value=True), \
             patch("app.api.routes.toolsets._load_instances_for_mutation", return_value=instances):
            result = await update_toolset_instance("i1", req, cs)

        assert result["status"] == "success"
        assert result["instance"]["instanceName"] == "MariaDB2"
        assert result["instance"]["auth"]["database"] == "mydb updated new"
        assert result["instance"]["auth"]["host"] == "localhost"

    @pytest.mark.asyncio
    async def test_update_non_oauth_auth_config_full_replace(self) -> None:
        """Omitted keys in authConfig are removed (not merged with previous instance.auth)."""
        from app.api.routes.toolsets import update_toolset_instance
        cs = AsyncMock()
        cs.set_config = AsyncMock()
        bridge_cas(cs)
        _holds_the_instances(cs, lambda: instances)

        instances = [
            {
                "_id": "i1",
                "orgId": "o1",
                "instanceName": "MariaDB",
                "toolsetType": "mariadb",
                "authType": "BASIC_AUTH",
                "auth": {"host": "localhost", "port": "3306", "database": "keep"},
            }
        ]
        req = _make_request(body_dict={"authConfig": {"host": "other", "port": "3307"}})
        req.app.state.toolset_registry = _make_registry("mariadb", ["BASIC_AUTH"])

        with patch("app.api.routes.toolsets._check_user_is_admin", return_value=True), \
             patch("app.api.routes.toolsets._load_instances_for_mutation", return_value=instances):
            result = await update_toolset_instance("i1", req, cs)

        assert result["instance"]["auth"] == {"host": "other", "port": "3307"}
        assert "database" not in result["instance"]["auth"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("address", "signed_out"), [("https://b.example.com", 2), ("https://a.example.com", 0)])
    async def test_a_changed_server_address_signs_every_user_out(self, address: str, signed_out: int) -> None:
        """A member's own token must not go to a server they did not give it to."""
        from app.api.routes.toolsets import update_toolset_instance
        cs = AsyncMock()
        bridge_cas(cs)
        _holds_the_instances(cs, lambda: instances)

        instances = [
            {
                "_id": "i1",
                "orgId": "o1",
                "instanceName": "Team Jira",
                "toolsetType": "jira",
                "authType": "API_TOKEN",
                "auth": {"baseUrl": "https://a.example.com"},
            }
        ]
        req = _make_request(body_dict={"authConfig": {"baseUrl": address}})
        with patch("app.api.routes.toolsets._check_user_is_admin", return_value=True), \
             patch("app.api.routes.toolsets._load_instances_for_mutation", return_value=instances), \
             patch("app.api.routes.toolsets._declared_destination_fields", return_value={"baseUrl"}), \
             patch("app.api.routes.toolsets._declared_field_defaults", return_value={}), \
             patch("app.api.routes.toolsets._refuse_unreachable_addresses"), \
             patch("app.api.routes.toolsets._refuse_unusable_settings"), \
             patch("app.api.routes.toolsets._secret_auth_fields", return_value=set()), \
             patch("app.api.routes.toolsets._deauth_all_instance_users", return_value=2):
            result = await update_toolset_instance("i1", req, cs)

        assert result["deauthenticatedUserCount"] == signed_out

    @pytest.mark.asyncio
    async def test_rename_conflict(self) -> None:
        from app.api.routes.toolsets import update_toolset_instance
        cs = AsyncMock()

        instances = [
            {"_id": "i1", "orgId": "o1", "instanceName": "Old", "toolsetType": "jira", "authType": "API_TOKEN"},
            {"_id": "i2", "orgId": "o1", "instanceName": "Taken", "toolsetType": "jira", "authType": "API_TOKEN"},
        ]
        req = _make_request(body_dict={"instanceName": "Taken"})
        req.app.state.toolset_registry = _make_registry("jira")

        with patch("app.api.routes.toolsets._check_user_is_admin", return_value=True), \
             patch("app.api.routes.toolsets._load_instances_for_mutation", return_value=instances):
            with pytest.raises(HTTPException) as exc:
                await update_toolset_instance("i1", req, cs)
            assert exc.value.status_code == 409

    @pytest.mark.asyncio
    async def test_update_oauth_switch_config_id(self) -> None:
        """Cover lines 1615-1623 (switch to a different OAuth config)."""
        from app.api.routes.toolsets import update_toolset_instance
        cs = AsyncMock()
        cs.set_config = AsyncMock()
        bridge_cas(cs)
        _holds_the_instances(cs, lambda: instances)

        instances = [{"_id": "i1", "orgId": "o1", "instanceName": "Google", "toolsetType": "google", "authType": "OAUTH", "oauthConfigId": "oc-old"}]
        req = _make_request(body_dict={"oauthConfigId": "oc-new"})
        req.app.state.toolset_registry = _make_registry("google", ["OAUTH"])

        with patch("app.api.routes.toolsets._check_user_is_admin", return_value=True), \
             patch("app.api.routes.toolsets._load_instances_for_mutation", return_value=instances), \
             patch("app.api.routes.toolsets._get_oauth_config_by_id", return_value={"_id": "oc-new"}), \
             patch("app.api.routes.toolsets._deauth_all_instance_users", return_value=2):
            result = await update_toolset_instance("i1", req, cs)

        assert result["status"] == "success"
        assert "2 user(s)" in result["message"]

    @pytest.mark.asyncio
    async def test_update_oauth_switch_config_not_found(self) -> None:
        """Cover line 1618 (switch to non-existent OAuth config)."""
        from app.api.routes.toolsets import update_toolset_instance
        cs = AsyncMock()

        instances = [{"_id": "i1", "orgId": "o1", "instanceName": "Google", "toolsetType": "google", "authType": "OAUTH", "oauthConfigId": "oc-old"}]
        req = _make_request(body_dict={"oauthConfigId": "oc-missing"})
        req.app.state.toolset_registry = _make_registry("google", ["OAUTH"])

        with patch("app.api.routes.toolsets._check_user_is_admin", return_value=True), \
             patch("app.api.routes.toolsets._load_instances_for_mutation", return_value=instances), \
             patch("app.api.routes.toolsets._get_oauth_config_by_id", return_value=None):
            with pytest.raises(HTTPException) as exc:
                await update_toolset_instance("i1", req, cs)
            assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_update_oauth_new_credentials(self) -> None:
        """Cover lines 1628-1646 (update OAuth credentials)."""
        from app.api.routes.toolsets import update_toolset_instance
        cs = AsyncMock()
        cs.set_config = AsyncMock()
        bridge_cas(cs)
        _holds_the_instances(cs, lambda: instances)

        instances = [{"_id": "i1", "orgId": "o1", "instanceName": "Google", "toolsetType": "google", "authType": "OAUTH", "oauthConfigId": "oc-1"}]
        req = _make_request(body_dict={
            "authConfig": {"clientId": "new-cid", "clientSecret": "new-csec"},
            "baseUrl": "http://localhost:3000",
        })
        registry = _make_registry("google", ["OAUTH"])
        req.app.state.toolset_registry = registry

        with patch("app.api.routes.toolsets._check_user_is_admin", return_value=True), \
             patch("app.api.routes.toolsets._load_instances_for_mutation", return_value=instances), \
             patch("app.api.routes.toolsets._create_or_update_toolset_oauth_config", return_value="oc-new"), \
             patch("app.api.routes.toolsets._deauth_all_instance_users", return_value=1):
            result = await update_toolset_instance("i1", req, cs)

        assert result["status"] == "success"

    @pytest.mark.asyncio
    async def test_update_set_config_fails(self) -> None:
        """Cover lines 1654-1656."""
        from app.api.routes.toolsets import update_toolset_instance
        cs = AsyncMock()
        cs.set_config = AsyncMock(side_effect=Exception("etcd down"))
        bridge_cas(cs)
        _holds_the_instances(cs, lambda: instances)

        instances = [{"_id": "i1", "orgId": "o1", "instanceName": "Jira", "toolsetType": "jira", "authType": "API_TOKEN"}]
        req = _make_request(body_dict={"instanceName": "Updated"})
        req.app.state.toolset_registry = _make_registry("jira")

        with patch("app.api.routes.toolsets._check_user_is_admin", return_value=True), \
             patch("app.api.routes.toolsets._load_instances_for_mutation", return_value=instances):
            with pytest.raises(HTTPException) as exc:
                await update_toolset_instance("i1", req, cs)
            assert exc.value.status_code == 500

    @pytest.mark.asyncio
    async def test_update_base_url_resolution(self) -> None:
        """Cover lines 1599-1612 (base_url resolution from config for OAuth update)."""
        from app.api.routes.toolsets import update_toolset_instance
        cs = AsyncMock()

        call_count = 0
        async def mock_get(path, default=None, use_cache=True, raise_on_error=False):
            nonlocal call_count
            if "endpoints" in path:
                # Frontend config with nested dict
                return {"frontend": {"publicEndpoint": "https://app.example.com"}}
            return default or []

        cs.get_config = mock_get
        bridge_cas(cs)
        _holds_the_instances(cs, lambda: instances)
        cs.set_config = AsyncMock()

        instances = [{"_id": "i1", "orgId": "o1", "instanceName": "Google", "toolsetType": "google", "authType": "OAUTH", "oauthConfigId": "oc-1"}]
        req = _make_request(body_dict={
            "authConfig": {"clientId": "cid", "clientSecret": "csec"},
        })
        registry = _make_registry("google", ["OAUTH"])
        req.app.state.toolset_registry = registry

        with patch("app.api.routes.toolsets._check_user_is_admin", return_value=True), \
             patch("app.api.routes.toolsets._load_instances_for_mutation", return_value=instances), \
             patch("app.api.routes.toolsets._create_or_update_toolset_oauth_config", return_value="oc-1"), \
             patch("app.api.routes.toolsets._deauth_all_instance_users", return_value=0):
            result = await update_toolset_instance("i1", req, cs)

        assert result["status"] == "success"

    @pytest.mark.asyncio
    async def test_update_base_url_resolution_exception(self) -> None:
        """Cover lines 1610-1612 (base_url resolution exception)."""
        from app.api.routes.toolsets import update_toolset_instance
        cs = AsyncMock()

        async def mock_get(path, default=None, use_cache=True, raise_on_error=False):
            if "endpoints" in path:
                raise Exception("config fail")
            return default or []

        cs.get_config = mock_get
        bridge_cas(cs)
        _holds_the_instances(cs, lambda: instances)
        cs.set_config = AsyncMock()

        instances = [{"_id": "i1", "orgId": "o1", "instanceName": "Google", "toolsetType": "google", "authType": "OAUTH", "oauthConfigId": "oc-1"}]
        req = _make_request(body_dict={
            "authConfig": {"clientId": "cid", "clientSecret": "csec"},
        })
        registry = _make_registry("google", ["OAUTH"])
        req.app.state.toolset_registry = registry

        with patch("app.api.routes.toolsets._check_user_is_admin", return_value=True), \
             patch("app.api.routes.toolsets._load_instances_for_mutation", return_value=instances), \
             patch("app.api.routes.toolsets._create_or_update_toolset_oauth_config", return_value="oc-1"), \
             patch("app.api.routes.toolsets._deauth_all_instance_users", return_value=0):
            result = await update_toolset_instance("i1", req, cs)

        assert result["status"] == "success"


class TestDeleteToolsetInstanceRoute:
    """Cover delete_toolset_instance handler (lines 1680-1818)."""

    @pytest.mark.asyncio
    async def test_delete_instance_success(self) -> None:
        from app.api.routes.toolsets import delete_toolset_instance
        cs = AsyncMock()
        cs.set_config = AsyncMock()
        # The write replays its change onto a fresh read of the whole list (TSC-21).
        cs.get_config = AsyncMock(side_effect=lambda *_a, **_k: list(instances))
        bridge_cas(cs)
        cs.list_keys_in_directory = AsyncMock(return_value=[])

        instances = [{"_id": "i1", "orgId": "o1", "instanceName": "Jira", "toolsetType": "jira"}]
        req = _make_request()
        req.app.state.toolset_registry = _make_registry("jira")

        mock_gp = AsyncMock()
        mock_gp.check_toolset_instance_in_use = AsyncMock(return_value=[])

        with patch("app.api.routes.toolsets._check_user_is_admin", return_value=True), \
             patch("app.api.routes.toolsets._load_instances_for_mutation", return_value=instances), \
             patch("app.api.routes.toolsets._get_graph_provider", return_value=mock_gp):
            result = await delete_toolset_instance("i1", req, cs)

        assert result["status"] == "success"
        assert result["instanceId"] == "i1"

    @pytest.mark.asyncio
    async def test_delete_instance_with_credential_cleanup(self) -> None:
        """Cover lines 1747-1806 (credential cleanup)."""
        from app.api.routes.toolsets import delete_toolset_instance
        cs = AsyncMock()
        cs.set_config = AsyncMock()
        # The write replays its change onto a fresh read of the whole list (TSC-21).
        cs.get_config = AsyncMock(side_effect=lambda *_a, **_k: list(instances))
        bridge_cas(cs)
        cs.list_keys_in_directory = AsyncMock(return_value=["/services/toolsets/i1/user-1", "/services/toolsets/i1/user-2"])
        cs.delete_config = AsyncMock(return_value=True)

        instances = [{"_id": "i1", "orgId": "o1", "instanceName": "Jira", "toolsetType": "jira"}]
        req = _make_request()
        req.app.state.toolset_registry = _make_registry("jira")

        mock_gp = AsyncMock()
        mock_gp.check_toolset_instance_in_use = AsyncMock(return_value=[])

        mock_refresh = MagicMock(
            cancel_refresh_tasks_for_instance=MagicMock(return_value=1)
        )
        mock_startup = MagicMock()
        mock_startup.get_toolset_token_refresh_service.return_value = mock_refresh

        with patch("app.api.routes.toolsets._check_user_is_admin", return_value=True), \
             patch("app.api.routes.toolsets._load_instances_for_mutation", return_value=instances), \
             patch("app.api.routes.toolsets._get_graph_provider", return_value=mock_gp), \
             patch("app.connectors.core.base.token_service.startup_service.startup_service", mock_startup):
            result = await delete_toolset_instance("i1", req, cs)

        assert result["status"] == "success"
        assert result["deletedCredentialsCount"] == 2

    @pytest.mark.asyncio
    async def test_delete_instance_invalid_key_skipped(self) -> None:
        """Cover lines 1774/1776 (invalid key format warnings)."""
        from app.api.routes.toolsets import delete_toolset_instance
        cs = AsyncMock()
        cs.set_config = AsyncMock()
        # The write replays its change onto a fresh read of the whole list (TSC-21).
        cs.get_config = AsyncMock(side_effect=lambda *_a, **_k: list(instances))
        bridge_cas(cs)
        cs.list_keys_in_directory = AsyncMock(return_value=[
            "/services/toolsets/i1/user-1",
            "/services/other/path",  # different prefix
            "/services/toolsets/wrong-id/user-2",  # wrong instance id
        ])
        cs.delete_config = AsyncMock(return_value=True)

        instances = [{"_id": "i1", "orgId": "o1", "instanceName": "Jira", "toolsetType": "jira"}]
        req = _make_request()
        req.app.state.toolset_registry = _make_registry("jira")

        mock_gp = AsyncMock()
        mock_gp.check_toolset_instance_in_use = AsyncMock(return_value=[])

        with patch("app.api.routes.toolsets._check_user_is_admin", return_value=True), \
             patch("app.api.routes.toolsets._load_instances_for_mutation", return_value=instances), \
             patch("app.api.routes.toolsets._get_graph_provider", return_value=mock_gp):
            result = await delete_toolset_instance("i1", req, cs)

        assert result["deletedCredentialsCount"] == 1  # Only the valid key

    @pytest.mark.asyncio
    async def test_delete_instance_save_fails(self) -> None:
        """Cover lines 1804-1806."""
        from app.api.routes.toolsets import delete_toolset_instance
        cs = AsyncMock()
        cs.set_config = AsyncMock(side_effect=Exception("etcd fail"))
        bridge_cas(cs)
        cs.list_keys_in_directory = AsyncMock(return_value=[])

        instances = [{"_id": "i1", "orgId": "o1", "instanceName": "Jira", "toolsetType": "jira"}]
        req = _make_request()
        req.app.state.toolset_registry = _make_registry("jira")

        mock_gp = AsyncMock()
        mock_gp.check_toolset_instance_in_use = AsyncMock(return_value=[])

        with patch("app.api.routes.toolsets._check_user_is_admin", return_value=True), \
             patch("app.api.routes.toolsets._load_instances_for_mutation", return_value=instances), \
             patch("app.api.routes.toolsets._get_graph_provider", return_value=mock_gp):
            with pytest.raises(HTTPException) as exc:
                await delete_toolset_instance("i1", req, cs)
            assert exc.value.status_code == 500

    @pytest.mark.asyncio
    async def test_delete_credential_failure_keeps_the_instance(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A sign-in delete that fails in a way that is not an outage answers 500 and saves no list."""
        from app.api.routes.toolsets import delete_toolset_instance
        monkeypatch.delenv(CONTROL_PLANE_CREDENTIALS, raising=False)
        cs = AsyncMock()
        cs.set_config = AsyncMock()
        # The write replays its change onto a fresh read of the whole list (TSC-21).
        cs.get_config = AsyncMock(side_effect=lambda *_a, **_k: list(instances))
        bridge_cas(cs)
        cs.list_keys_in_directory = AsyncMock(return_value=["/services/toolsets/i1/user-1"])
        cs.delete_config = AsyncMock(side_effect=Exception("fail"))

        instances = [{"_id": "i1", "orgId": "o1", "instanceName": "Jira", "toolsetType": "jira"}]
        req = _make_request()
        req.app.state.toolset_registry = _make_registry("jira")

        mock_gp = AsyncMock()
        mock_gp.check_toolset_instance_in_use = AsyncMock(return_value=[])

        with patch("app.api.routes.toolsets._check_user_is_admin", return_value=True), \
             patch("app.api.routes.toolsets._load_instances_for_mutation", return_value=instances), \
             patch("app.api.routes.toolsets._get_graph_provider", return_value=mock_gp):
            with pytest.raises(HTTPException) as exc:
                await delete_toolset_instance("i1", req, cs)

        assert exc.value.status_code == 500
        cs.set_config.assert_not_awaited()


class TestGetMyToolsetsRoute:
    """Cover get_my_toolsets handler.

    Pass ``toolset_type=None`` on direct calls: @inject + FastAPI ``Query`` defaults
    are truthy objects, so omitting it makes ``_build_toolsets_list_response`` apply
    a bogus type filter and return no rows.
    """

    @pytest.mark.asyncio
    async def test_no_instances(self) -> None:
        from app.api.routes.toolsets import get_my_toolsets
        cs = AsyncMock()
        req = _make_request()
        req.app.state.toolset_registry = _make_registry("jira")

        with patch("app.api.routes.toolsets._load_toolset_instances", new_callable=AsyncMock, return_value=[]):
            result = await get_my_toolsets(
                req, search=None, page=1, limit=20,
                include_registry=False, toolset_type=None, auth_status=None,
                config_service=cs,
            )

        assert result["status"] == "success"
        assert result["toolsets"] == []

    @pytest.mark.asyncio
    async def test_with_search_filter(self) -> None:
        """Cover lines 1865-1866 (search filter)."""
        from app.api.routes.toolsets import get_my_toolsets
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=None)
        bridge_cas(cs)
        req = _make_request()
        registry = MagicMock()

        def _meta(toolset_type: str, **kwargs):
            meta_by_type = {
                "jira": {
                    "name": "jira",
                    "display_name": "Jira",
                    "description": "Issue tracking",
                    "category": "app",
                    "supported_auth_types": ["API_TOKEN"],
                    "tools": [],
                    "isInternal": False,
                },
                "slack": {
                    "name": "slack",
                    "display_name": "Slack",
                    "description": "Team chat",
                    "category": "app",
                    "supported_auth_types": ["OAUTH"],
                    "tools": [],
                    "isInternal": False,
                },
            }
            return meta_by_type.get(toolset_type)

        registry.get_toolset_metadata.side_effect = _meta
        registry.list_toolsets.return_value = ["jira", "slack"]
        req.app.state.toolset_registry = registry

        instances = [
            {"_id": "i1", "orgId": "o1", "instanceName": "Jira Main", "toolsetType": "jira", "authType": "API_TOKEN"},
            {"_id": "i2", "orgId": "o1", "instanceName": "Slack Main", "toolsetType": "slack", "authType": "OAUTH"},
        ]

        with patch("app.api.routes.toolsets._load_toolset_instances", new_callable=AsyncMock, return_value=instances):
            result = await get_my_toolsets(
                req, search="jira", page=1, limit=20,
                include_registry=False, toolset_type=None, auth_status=None,
                config_service=cs,
            )

        assert len(result["toolsets"]) == 1
        assert result["toolsets"][0]["instanceName"] == "Jira Main"

    @pytest.mark.asyncio
    async def test_with_auth_status_filter(self) -> None:
        """Cover lines 1997-2000 (auth_status filter)."""
        from app.api.routes.toolsets import get_my_toolsets
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value={"isAuthenticated": True})
        bridge_cas(cs)
        req = _make_request()
        registry = _make_registry("jira")
        req.app.state.toolset_registry = registry

        instances = [
            {"_id": "i1", "orgId": "o1", "instanceName": "Jira", "toolsetType": "jira", "authType": "API_TOKEN"},
        ]

        with patch("app.api.routes.toolsets._load_toolset_instances", new_callable=AsyncMock, return_value=instances):
            result = await get_my_toolsets(
                req, search=None, page=1, limit=20,
                include_registry=False, toolset_type=None, auth_status="not-authenticated",
                config_service=cs,
            )

        # All are authenticated, so filtering by not-authenticated should return empty
        assert result["filterCounts"]["authenticated"] == 1

    @pytest.mark.asyncio
    async def test_include_registry(self) -> None:
        """Cover lines 1938-1986 (includeRegistry)."""
        from app.api.routes.toolsets import get_my_toolsets
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=None)
        bridge_cas(cs)
        req = _make_request()
        registry = MagicMock()
        registry.list_toolsets.return_value = ["jira", "slack"]
        jira_meta = {
            "name": "jira", "display_name": "Jira", "description": "Issues",
            "category": "project", "supported_auth_types": ["API_TOKEN"],
            "tools": [{"name": "create_issue", "description": "Create issue"}],
            "isInternal": False,
        }
        slack_meta = {
            "name": "slack", "display_name": "Slack", "description": "Chat",
            "category": "comm", "supported_auth_types": ["OAUTH"],
            "tools": [], "isInternal": False,
        }
        registry.get_toolset_metadata.side_effect = lambda t, **kw: {"jira": jira_meta, "slack": slack_meta}.get(t)
        req.app.state.toolset_registry = registry

        instances = [{"_id": "i1", "orgId": "o1", "instanceName": "Jira", "toolsetType": "jira", "authType": "API_TOKEN"}]

        with patch("app.api.routes.toolsets._load_toolset_instances", new_callable=AsyncMock, return_value=instances):
            result = await get_my_toolsets(
                req, search=None, page=1, limit=20,
                include_registry=True, toolset_type=None, auth_status=None,
                config_service=cs,
            )

        # Should have both: jira from instances + slack from registry
        types = [t["toolsetType"] for t in result["toolsets"]]
        assert "jira" in types
        assert "slack" in types

    @pytest.mark.asyncio
    async def test_include_registry_exception_skips(self) -> None:
        """Internal toolsets and missing registry metadata are skipped (no rows)."""
        from app.api.routes.toolsets import get_my_toolsets
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=None)
        bridge_cas(cs)
        req = _make_request()
        registry = MagicMock()
        registry.list_toolsets.return_value = ["internal_tool", "broken"]

        def side_effect(t, **kw):
            if t == "internal_tool":
                return {"name": "internal_tool", "isInternal": True}
            if t == "broken":
                return None
            raise AssertionError(f"unexpected toolset {t!r}")

        registry.get_toolset_metadata.side_effect = side_effect
        req.app.state.toolset_registry = registry

        with patch("app.api.routes.toolsets._load_toolset_instances", new_callable=AsyncMock, return_value=[]):
            result = await get_my_toolsets(
                req, search=None, page=1, limit=20,
                include_registry=True, toolset_type=None, auth_status=None,
                config_service=cs,
            )

        assert result["toolsets"] == []

    @pytest.mark.asyncio
    async def test_non_oauth_with_auth_stored(self) -> None:
        """Cover line 1906 (auth stored for non-OAuth type)."""
        from app.api.routes.toolsets import get_my_toolsets
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value={"isAuthenticated": True, "auth": {"apiToken": "tok123"}})
        bridge_cas(cs)
        req = _make_request()
        registry = _make_registry("jira")
        req.app.state.toolset_registry = registry

        instances = [{"_id": "i1", "orgId": "o1", "instanceName": "Jira", "toolsetType": "jira", "authType": "API_TOKEN"}]

        with patch("app.api.routes.toolsets._load_toolset_instances", new_callable=AsyncMock, return_value=instances):
            result = await get_my_toolsets(
                req, search=None, page=1, limit=20,
                include_registry=False, toolset_type=None, auth_status=None,
                config_service=cs,
            )

        # The caller's own stored secret is listed masked, never in clear.
        from app.config.redaction import REDACTED_PLACEHOLDER
        assert result["toolsets"][0]["auth"] == {"apiToken": REDACTED_PLACEHOLDER}


class TestAuthenticateToolsetInstanceRoute:
    """Cover authenticate_toolset_instance handler."""

    @pytest.mark.asyncio
    async def test_authenticate_api_token(self) -> None:
        from app.api.routes.toolsets import authenticate_toolset_instance
        cs = AsyncMock()
        cs.set_config = AsyncMock()
        bridge_cas(cs)

        instances = [{"_id": "i1", "orgId": "o1", "instanceName": "Jira", "toolsetType": "jira", "authType": "API_TOKEN"}]
        req = _make_request(body_dict={"auth": {"apiToken": "my-token"}})

        with patch("app.api.routes.toolsets._load_toolset_instances", return_value=instances):
            result = await authenticate_toolset_instance("i1", req, cs)

        assert result["status"] == "success"
        cs.set_config.assert_called_once()

    @pytest.mark.asyncio
    async def test_authenticate_oauth_rejected(self) -> None:
        from app.api.routes.toolsets import authenticate_toolset_instance
        cs = AsyncMock()

        instances = [{"_id": "i1", "orgId": "o1", "instanceName": "Google", "toolsetType": "google", "authType": "OAUTH"}]
        req = _make_request(body_dict={"auth": {"apiToken": "x"}})

        with patch("app.api.routes.toolsets._load_toolset_instances", return_value=instances):
            with pytest.raises(HTTPException) as exc:
                await authenticate_toolset_instance("i1", req, cs)
            assert exc.value.status_code == 400

    @pytest.mark.asyncio
    async def test_authenticate_no_auth(self) -> None:
        from app.api.routes.toolsets import authenticate_toolset_instance
        cs = AsyncMock()

        instances = [{"_id": "i1", "orgId": "o1", "instanceName": "Jira", "toolsetType": "jira", "authType": "API_TOKEN"}]
        req = _make_request(body_dict={"auth": {}})

        with patch("app.api.routes.toolsets._load_toolset_instances", return_value=instances):
            with pytest.raises(HTTPException) as exc:
                await authenticate_toolset_instance("i1", req, cs)
            assert exc.value.status_code == 400

    @pytest.mark.asyncio
    async def test_authenticate_save_fails(self) -> None:
        """Cover lines 2091-2093 (save failure)."""
        from app.api.routes.toolsets import authenticate_toolset_instance
        cs = AsyncMock()
        cs.set_config = AsyncMock(side_effect=Exception("etcd down"))
        bridge_cas(cs)

        instances = [{"_id": "i1", "orgId": "o1", "instanceName": "Jira", "toolsetType": "jira", "authType": "API_TOKEN"}]
        req = _make_request(body_dict={"auth": {"apiToken": "tok"}})

        with patch("app.api.routes.toolsets._load_toolset_instances", return_value=instances):
            with pytest.raises(HTTPException) as exc:
                await authenticate_toolset_instance("i1", req, cs)
            assert exc.value.status_code == 500


class TestUpdateToolsetCredentialsRoute:
    """Cover update_toolset_credentials handler."""

    @pytest.mark.asyncio
    async def test_update_credentials(self) -> None:
        from app.api.routes.toolsets import update_toolset_credentials
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value={"isAuthenticated": True, "auth": {"apiToken": "old"}})
        bridge_cas(cs)
        cs.set_config = AsyncMock()

        req = _make_request(body_dict={"auth": {"apiToken": "new-token"}})

        result = await update_toolset_credentials("i1", req, cs)
        assert result["status"] == "success"

    @pytest.mark.asyncio
    async def test_update_credentials_not_found(self) -> None:
        from app.api.routes.toolsets import update_toolset_credentials
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=None)
        bridge_cas(cs)

        req = _make_request(body_dict={"auth": {"apiToken": "new"}})

        with pytest.raises(HTTPException) as exc:
            await update_toolset_credentials("i1", req, cs)
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_update_credentials_save_fails(self) -> None:
        """Cover lines 2133-2135."""
        from app.api.routes.toolsets import update_toolset_credentials
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value={"isAuthenticated": True, "auth": {}})
        bridge_cas(cs)
        cs.set_config = AsyncMock(side_effect=Exception("fail"))

        req = _make_request(body_dict={"auth": {"apiToken": "new"}})

        with pytest.raises(HTTPException) as exc:
            await update_toolset_credentials("i1", req, cs)
        assert exc.value.status_code == 500


class TestRemoveToolsetCredentialsRoute:
    """Cover remove_toolset_credentials handler."""

    @pytest.mark.asyncio
    async def test_remove_credentials(self) -> None:
        from app.api.routes.toolsets import remove_toolset_credentials
        cs = AsyncMock()
        cs.delete_config = AsyncMock()

        req = _make_request()

        with patch("app.connectors.core.base.token_service.startup_service.startup_service") as mock_ss:
            mock_ss.get_toolset_token_refresh_service.return_value = MagicMock(cancel_refresh_task=MagicMock())
            result = await remove_toolset_credentials("i1", req, cs)

        assert result["status"] == "success"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("error", "status"),
        [(Exception("fail"), 500), (ConnectionError("store unreachable"), 503)],
    )
    async def test_remove_credentials_delete_fails(self, error: Exception, status: int) -> None:
        """A failed delete is never a success: a store that can't answer is a 503, anything else a 500."""
        from app.api.routes.toolsets import remove_toolset_credentials
        cs = AsyncMock()
        cs.delete_config = AsyncMock(side_effect=error)

        req = _make_request()

        with patch("app.connectors.core.base.token_service.startup_service.startup_service") as mock_ss:
            mock_ss.get_toolset_token_refresh_service.return_value = None
            with pytest.raises(HTTPException) as exc:
                await remove_toolset_credentials("i1", req, cs)

        assert exc.value.status_code == status
        if status == 500:
            assert exc.value.detail == "Failed to remove credentials."


class TestReauthenticateToolsetInstanceRoute:
    """Cover reauthenticate_toolset_instance handler."""

    @pytest.mark.asyncio
    async def test_reauthenticate(self) -> None:
        from app.api.routes.toolsets import reauthenticate_toolset_instance
        cs = AsyncMock()
        cs.delete_config = AsyncMock()

        instances = [{"_id": "i1", "orgId": "o1", "instanceName": "Jira", "toolsetType": "jira"}]
        req = _make_request()

        with patch("app.api.routes.toolsets._load_toolset_instances", return_value=instances), \
             patch("app.connectors.core.base.token_service.startup_service.startup_service") as mock_ss:
            mock_ss.get_toolset_token_refresh_service.return_value = MagicMock(cancel_refresh_task=MagicMock())
            result = await reauthenticate_toolset_instance("i1", req, cs)

        assert result["status"] == "success"

    @pytest.mark.asyncio
    async def test_reauthenticate_delete_fails(self) -> None:
        """Cover lines 2208-2210."""
        from app.api.routes.toolsets import reauthenticate_toolset_instance
        cs = AsyncMock()
        cs.delete_config = AsyncMock(side_effect=Exception("fail"))

        instances = [{"_id": "i1", "orgId": "o1", "instanceName": "Jira", "toolsetType": "jira"}]
        req = _make_request()

        with patch("app.api.routes.toolsets._load_toolset_instances", return_value=instances), \
             patch("app.connectors.core.base.token_service.startup_service.startup_service") as mock_ss:
            mock_ss.get_toolset_token_refresh_service.return_value = None
            with pytest.raises(HTTPException) as exc:
                await reauthenticate_toolset_instance("i1", req, cs)
            assert exc.value.status_code == 500


class TestGetInstanceStatusRoute:
    """Cover get_instance_status handler (lines 2617-2649)."""

    @pytest.mark.asyncio
    async def test_get_status_authenticated(self) -> None:
        from app.api.routes.toolsets import get_instance_status
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value={"isAuthenticated": True})
        bridge_cas(cs)

        instances = [{"_id": "i1", "orgId": "o1", "instanceName": "Jira", "toolsetType": "jira", "authType": "API_TOKEN"}]
        req = _make_request()

        with patch("app.api.routes.toolsets._load_toolset_instances", return_value=instances):
            result = await get_instance_status("i1", req, cs)

        assert result["isAuthenticated"] is True

    @pytest.mark.asyncio
    async def test_get_status_with_the_sign_in_unreadable_is_503_not_signed_out(self) -> None:
        """A sign-in record that could not be read is not "not signed in" (read_oauth_config's rule)."""
        from app.api.routes.toolsets import get_instance_status
        cs = AsyncMock()
        cs.get_config = AsyncMock(side_effect=Exception("fail"))
        bridge_cas(cs)

        instances = [{"_id": "i1", "orgId": "o1", "instanceName": "Jira", "toolsetType": "jira", "authType": "API_TOKEN"}]
        req = _make_request()

        with patch("app.api.routes.toolsets._load_toolset_instances", return_value=instances):
            with pytest.raises(HTTPException) as caught:
                await get_instance_status("i1", req, cs)

        assert caught.value.status_code == 503


class TestGetInstanceDetailRoute:
    """Cover get_toolset_instance handler (lines 1420-1500)."""

    @pytest.mark.asyncio
    async def test_get_instance_admin_with_oauth(self) -> None:
        """Cover lines 1471-1498 (admin OAuth config and user count)."""
        from app.api.routes.toolsets import get_toolset_instance
        cs = AsyncMock()

        async def mock_get(path, default=None, use_cache=True, raise_on_error=False):
            return default or []

        cs.get_config = mock_get
        bridge_cas(cs)
        cs.list_keys_in_directory = AsyncMock(return_value=["/services/toolsets/i1/u1", "/services/toolsets/i1/u2"])

        instances = [{"_id": "i1", "orgId": "o1", "instanceName": "Google", "toolsetType": "google", "authType": "OAUTH", "oauthConfigId": "oc-1"}]
        req = _make_request()
        registry = _make_registry("google", ["OAUTH"])
        req.app.state.toolset_registry = registry

        with patch("app.api.routes.toolsets._check_user_is_admin", return_value=True), \
             patch("app.api.routes.toolsets._load_toolset_instances", return_value=instances), \
             patch("app.api.routes.toolsets._get_oauth_config_by_id", return_value={"_id": "oc-1", "oauthInstanceName": "My OAuth", "config": {"clientId": "cid", "clientSecret": "csec"}}):
            result = await get_toolset_instance("i1", req, cs)

        assert result["instance"]["authenticatedUserCount"] == 2
        assert result["instance"]["oauthConfig"]["clientId"] == "cid"

    @pytest.mark.asyncio
    async def test_get_instance_admin_oauth_config_exception(self) -> None:
        """Cover line 1488-1489 (OAuth config fetch exception)."""
        from app.api.routes.toolsets import get_toolset_instance
        cs = AsyncMock()
        cs.list_keys_in_directory = AsyncMock(side_effect=Exception("fail"))

        instances = [{"_id": "i1", "orgId": "o1", "instanceName": "Google", "toolsetType": "google", "authType": "OAUTH", "oauthConfigId": "oc-1"}]
        req = _make_request()
        registry = _make_registry("google", ["OAUTH"])
        req.app.state.toolset_registry = registry

        with patch("app.api.routes.toolsets._check_user_is_admin", return_value=True), \
             patch("app.api.routes.toolsets._load_toolset_instances", return_value=instances), \
             patch("app.api.routes.toolsets._get_oauth_config_by_id", side_effect=Exception("fail")):
            result = await get_toolset_instance("i1", req, cs)

        assert result["instance"]["authenticatedUserCount"] == 0


class TestListToolsetOauthConfigs:
    """Cover list_toolset_oauth_configs handler."""

    @pytest.mark.asyncio
    async def test_admin_sees_full_config(self) -> None:
        """Cover line 2451-2461."""
        from app.api.routes.toolsets import list_toolset_oauth_configs
        cs = AsyncMock()

        configs = [{"_id": "oc-1", "orgId": "o1", "config": {"clientId": "cid", "clientSecret": "csec"}}]

        req = _make_request()
        with patch("app.api.routes.toolsets._check_user_is_admin", return_value=True), \
             patch("app.api.routes.toolsets._get_oauth_configs_for_type", return_value=configs):
            result = await list_toolset_oauth_configs("google", req, cs)

        assert result["total"] == 1
        assert result["oauthConfigs"][0]["clientId"] == "cid"
        assert result["oauthConfigs"][0]["clientSecretSet"] is True


class TestUpdateToolsetOauthConfig:
    """Cover update_toolset_oauth_config handler."""

    @pytest.mark.asyncio
    async def test_update_oauth_config(self) -> None:
        """Cover lines 2466-2537."""
        from app.api.routes.toolsets import update_toolset_oauth_config
        cs = AsyncMock()

        async def mock_get(path, default=None, use_cache=True, raise_on_error=False):
            if "endpoints" in path:
                return {"frontend": {"publicEndpoint": "http://localhost:3000"}}
            return default or []

        cs.get_config = mock_get
        bridge_cas(cs)
        cs.set_config = AsyncMock()

        req = _make_request(body_dict={"authConfig": {"clientId": "new-id", "clientSecret": "new-sec"}})
        registry = _make_registry("google", ["OAUTH"])
        req.app.state.toolset_registry = registry

        with patch("app.api.routes.toolsets._check_user_is_admin", return_value=True), \
             patch("app.api.routes.toolsets._get_oauth_config_by_id", return_value={"_id": "oc-1", "orgId": "o1", "oauthInstanceName": "app"}), \
             patch("app.api.routes.toolsets._create_or_update_toolset_oauth_config", return_value="oc-1"), \
             patch("app.api.routes.toolsets._load_toolset_instances", return_value=[{"_id": "i1", "orgId": "o1", "oauthConfigId": "oc-1"}]), \
             patch("app.api.routes.toolsets._deauth_all_instance_users", return_value=3):
            result = await update_toolset_oauth_config("google", "oc-1", req, cs)

        assert result["deauthenticatedUserCount"] == 3

    @pytest.mark.asyncio
    async def test_update_oauth_config_not_admin(self) -> None:
        from app.api.routes.toolsets import update_toolset_oauth_config
        cs = AsyncMock()
        req = _make_request(body_dict={})

        with patch("app.api.routes.toolsets._check_user_is_admin", return_value=False):
            with pytest.raises(HTTPException) as exc:
                await update_toolset_oauth_config("google", "oc-1", req, cs)
            assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_update_oauth_config_base_url_fallback(self) -> None:
        """Cover lines 2495-2500 (base_url fallback from config)."""
        from app.api.routes.toolsets import update_toolset_oauth_config
        cs = AsyncMock()

        async def mock_get(path, default=None, use_cache=True, raise_on_error=False):
            if "endpoints" in path:
                raise Exception("fail")
            return default or []

        cs.get_config = mock_get
        bridge_cas(cs)
        cs.set_config = AsyncMock()

        req = _make_request(body_dict={"authConfig": {"clientId": "c", "clientSecret": "s"}})
        registry = _make_registry("google", ["OAUTH"])
        req.app.state.toolset_registry = registry

        with patch("app.api.routes.toolsets._check_user_is_admin", return_value=True), \
             patch("app.api.routes.toolsets._get_oauth_config_by_id", return_value={"_id": "oc-1", "orgId": "o1", "oauthInstanceName": "app"}), \
             patch("app.api.routes.toolsets._create_or_update_toolset_oauth_config", return_value="oc-1"), \
             patch("app.api.routes.toolsets._load_toolset_instances", return_value=[]):
            result = await update_toolset_oauth_config("google", "oc-1", req, cs)

        assert result["status"] == "success"


class TestDeleteToolsetOauthConfig:
    """Cover delete_toolset_oauth_config handler."""

    @pytest.mark.asyncio
    async def test_delete_config_success(self) -> None:
        """Cover lines 2540-2592."""
        from app.api.routes.toolsets import delete_toolset_oauth_config
        cs = AsyncMock()
        cs.set_config = AsyncMock()
        bridge_cas(cs)

        req = _make_request()
        with patch("app.api.routes.toolsets._check_user_is_admin", return_value=True), \
             patch("app.api.routes.toolsets._get_oauth_config_by_id", return_value={"_id": "oc-1"}), \
             patch("app.api.routes.toolsets._load_toolset_instances", return_value=[]), \
             patch("app.api.routes.toolsets._get_oauth_configs_for_type", return_value=[{"_id": "oc-1"}, {"_id": "oc-2"}]):
            result = await delete_toolset_oauth_config("google", "oc-1", req, cs)

        assert result["status"] == "success"

    @pytest.mark.asyncio
    async def test_delete_config_in_use(self) -> None:
        """Cover line 2573 (instances using config)."""
        from app.api.routes.toolsets import delete_toolset_oauth_config
        cs = AsyncMock()

        instances = [{"_id": "i1", "orgId": "o1", "instanceName": "Google", "oauthConfigId": "oc-1"}]
        req = _make_request()

        with patch("app.api.routes.toolsets._check_user_is_admin", return_value=True), \
             patch("app.api.routes.toolsets._get_oauth_config_by_id", return_value={"_id": "oc-1"}), \
             patch("app.api.routes.toolsets._load_toolset_instances", return_value=instances):
            with pytest.raises(HTTPException) as exc:
                await delete_toolset_oauth_config("google", "oc-1", req, cs)
            assert exc.value.status_code == 409

    @pytest.mark.asyncio
    async def test_delete_config_save_fails(self) -> None:
        """Cover lines 2588-2590."""
        from app.api.routes.toolsets import delete_toolset_oauth_config
        cs = AsyncMock()
        cs.set_config = AsyncMock(side_effect=Exception("etcd fail"))
        bridge_cas(cs)

        req = _make_request()
        with patch("app.api.routes.toolsets._check_user_is_admin", return_value=True), \
             patch("app.api.routes.toolsets._get_oauth_config_by_id", return_value={"_id": "oc-1"}), \
             patch("app.api.routes.toolsets._load_toolset_instances", return_value=[]), \
             patch("app.api.routes.toolsets._get_oauth_configs_for_type", return_value=[{"_id": "oc-1"}]):
            with pytest.raises(HTTPException) as exc:
                await delete_toolset_oauth_config("google", "oc-1", req, cs)
            assert exc.value.status_code == 500


# ============================================================================
# Additional coverage tests for uncovered lines
# ============================================================================

class TestGetOauthCredentialsFetchFromInstance:
    """Cover lines 142->149, 176->191, 188->191 in get_oauth_credentials_for_toolset."""

    @pytest.mark.asyncio
    async def test_fetch_oauth_config_id_from_instance_when_missing(self) -> None:
        """Cover lines 164-189: missing oauthConfigId, fetched from instance."""
        from app.api.routes.toolset_resolvers import get_oauth_credentials_for_toolset
        cs = AsyncMock()

        # First call: instances path returns list with matching instance
        # Second call: OAuth config path returns list with matching config
        async def side_effect(path, default=None, use_cache=True):
            if "toolset-instances" in path:
                return [{"_id": "inst1", "oauthConfigId": "oc-1"}]
            elif "oauths/toolsets" in path:
                return [{"_id": "oc-1", "config": {"clientId": "cid", "clientSecret": "csec"}}]
            return default

        cs.get_config = AsyncMock(side_effect=side_effect)
        bridge_cas(cs)
        lg = logging.getLogger("test")

        config = {
            "toolsetType": "google",
            "instanceId": "inst1",
            # no oauthConfigId
        }
        result = await get_oauth_credentials_for_toolset(config, cs, lg)
        assert result["clientId"] == "cid"

    @pytest.mark.asyncio
    async def test_fetch_oauth_config_id_from_instance_exception(self) -> None:
        """Cover lines 187-189: exception when fetching instance."""
        from app.api.routes.toolset_resolvers import get_oauth_credentials_for_toolset
        cs = AsyncMock()
        lg = logging.getLogger("test")

        call_count = 0
        async def side_effect(path, default=None, use_cache=True):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise RuntimeError("etcd fail")
            return default

        cs.get_config = AsyncMock(side_effect=side_effect)
        bridge_cas(cs)
        config = {"toolsetType": "google", "instanceId": "inst1"}
        with pytest.raises(ValueError, match="No oauthConfigId found"):
            await get_oauth_credentials_for_toolset(config, cs, lg)

    @pytest.mark.asyncio
    async def test_instances_not_list(self) -> None:
        """Cover line 176->191: instances returned is not a list."""
        from app.api.routes.toolset_resolvers import get_oauth_credentials_for_toolset
        cs = AsyncMock()
        lg = logging.getLogger("test")

        async def side_effect(path, default=None, use_cache=True):
            if "toolset-instances" in path:
                return "not a list"
            return default

        cs.get_config = AsyncMock(side_effect=side_effect)
        bridge_cas(cs)
        config = {"toolsetType": "google", "instanceId": "inst1"}
        with pytest.raises(ValueError, match="No oauthConfigId found"):
            await get_oauth_credentials_for_toolset(config, cs, lg)


class TestEncodeStateException:
    """Cover lines 1015-1016: exception in _encode_state_with_instance."""

    def test_encode_state_exception(self) -> None:
        from app.api.routes.toolsets import (
            OAuthConfigError,
            _encode_state_with_instance,
        )
        with patch("json.dumps", side_effect=TypeError("not serializable")):
            with pytest.raises(OAuthConfigError):
                _encode_state_with_instance("state", "inst", "user")


class TestRegistryEndpointIncludeToolCountNotTools:
    """Cover line 1069: include_tool_count=True but include_tools=False."""

    @pytest.mark.asyncio
    async def test_toolset_count_no_tools(self) -> None:
        from app.api.routes.toolsets import get_toolset_registry_endpoint
        registry = _make_registry("jira", tools=[{"name": "search"}])
        req = _make_request()
        req.app.state.toolset_registry = registry

        result = await get_toolset_registry_endpoint(
            req, page=1, limit=20, search=None,
            include_tools=False, include_tool_count=True, group_by_category=True,
        )
        assert result["status"] == "success"
        # Tools should be empty list since include_tools=False
        for ts in result["toolsets"]:
            assert ts["tools"] == []


class TestGetAllToolsFilterByTag:
    """Cover line 1134, 1144: filter by tag and search in get_all_tools."""

    @pytest.mark.asyncio
    async def test_filter_by_tag(self) -> None:
        from app.api.routes.toolsets import get_all_tools
        registry = _make_registry("jira", tools=[
            {"name": "search", "tags": ["query"], "description": "Search issues"},
            {"name": "create", "tags": ["write"], "description": "Create issues"},
        ])
        req = _make_request()
        req.app.state.toolset_registry = registry

        result = await get_all_tools(req, app_name=None, tag="query", search=None)
        assert len(result) == 1
        assert result[0]["tool_name"] == "search"

    @pytest.mark.asyncio
    async def test_filter_by_search(self) -> None:
        from app.api.routes.toolsets import get_all_tools
        registry = _make_registry("jira", tools=[
            {"name": "search_issues", "tags": [], "description": "Find issues"},
            {"name": "create_issue", "tags": [], "description": "Create a new issue"},
        ])
        req = _make_request()
        req.app.state.toolset_registry = registry

        result = await get_all_tools(req, app_name=None, tag=None, search="create")
        assert len(result) == 1
        assert result[0]["tool_name"] == "create_issue"

    @pytest.mark.asyncio
    async def test_internal_toolset_skipped(self) -> None:
        from app.api.routes.toolsets import get_all_tools
        registry = _make_registry("jira", tools=[{"name": "t1"}], internal=True)
        req = _make_request()
        req.app.state.toolset_registry = registry

        result = await get_all_tools(req, app_name=None, tag=None, search=None)
        assert len(result) == 0


class TestMyToolsetsFetchAuthException:
    """Cover lines 1893-1894: exception fetching user auth."""

    @pytest.mark.asyncio
    async def test_auth_fetch_fails_gracefully(self) -> None:
        from app.api.routes.toolsets import get_my_toolsets
        cs = AsyncMock()

        async def config_side_effect(path, default=None, use_cache=True, raise_on_error=False):
            if "/services/toolsets/i1/" in str(path):
                raise RuntimeError("etcd fail")
            return default

        cs.get_config = AsyncMock(side_effect=config_side_effect)
        bridge_cas(cs)

        registry = _make_registry("jira")
        req = _make_request()
        req.app.state.toolset_registry = registry
        instances = [{"_id": "i1", "orgId": "o1", "instanceName": "Test", "toolsetType": "jira", "authType": "API_TOKEN"}]

        with patch("app.api.routes.toolsets._load_toolset_instances", new_callable=AsyncMock, return_value=instances):
            result = await get_my_toolsets(
                req, search=None, page=1, limit=20,
                include_registry=False, toolset_type=None, auth_status=None,
                config_service=cs,
            )
        assert result["status"] == "success"
        # Auth fetch failed -> isAuthenticated should be False
        assert result["toolsets"][0]["isAuthenticated"] is False


class TestAuthenticateApiTokenEmpty:
    """Cover line 2069: API_TOKEN with empty apiToken."""

    @pytest.mark.asyncio
    async def test_api_token_empty(self) -> None:
        from app.api.routes.toolsets import authenticate_toolset_instance
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=[
            {"_id": "i1", "orgId": "o1", "authType": "API_TOKEN"}
        ])
        bridge_cas(cs)

        req = _make_request(body_dict={"auth": {"apiToken": "   "}})
        with pytest.raises(HTTPException) as exc:
            await authenticate_toolset_instance("i1", req, cs)
        assert exc.value.status_code == 400


class TestRemoveCredentialsException:
    """Cover lines 2160-2161: exception canceling refresh task."""

    @pytest.mark.asyncio
    async def test_cancel_refresh_task_fails(self) -> None:
        from app.api.routes.toolsets import remove_toolset_credentials
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=[
            {"_id": "i1", "orgId": "o1", "authType": "API_TOKEN"}
        ])
        bridge_cas(cs)
        cs.delete_config = AsyncMock()

        req = _make_request()
        mock_startup = MagicMock()
        mock_startup.get_toolset_token_refresh_service.side_effect = RuntimeError("fail")
        with patch.dict("sys.modules", {
            "app.connectors.core.base.token_service.startup_service": MagicMock(startup_service=mock_startup)
        }):
            result = await remove_toolset_credentials("i1", req, cs)
            assert result["status"] == "success"


class TestReauthenticateRefreshTaskException:
    """Cover lines 2203-2204: exception canceling refresh task in reauthenticate."""

    @pytest.mark.asyncio
    async def test_cancel_refresh_task_fails(self) -> None:
        from app.api.routes.toolsets import reauthenticate_toolset_instance
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=[
            {"_id": "i1", "orgId": "o1", "authType": "API_TOKEN"}
        ])
        bridge_cas(cs)
        cs.delete_config = AsyncMock()

        req = _make_request()
        # Mock the startup_service module to raise an exception
        mock_startup = MagicMock()
        mock_startup.get_toolset_token_refresh_service.side_effect = RuntimeError("fail")
        with patch.dict("sys.modules", {
            "app.connectors.core.base.token_service.startup_service": MagicMock(startup_service=mock_startup)
        }):
            result = await reauthenticate_toolset_instance("i1", req, cs)
            assert result["status"] == "success"


class TestDeleteToolsetOAuthConfigMoreThanMax:
    """Cover line 2573: more instances than MAX_AGENT_NAMES_DISPLAY."""

    @pytest.mark.asyncio
    async def test_more_than_max_display(self) -> None:
        from app.api.routes.toolsets import delete_toolset_oauth_config
        cs = AsyncMock()

        instances = [
            {"_id": f"i{i}", "orgId": "o1", "oauthConfigId": "oc-1", "instanceName": f"inst{i}"}
            for i in range(5)  # More than MAX_AGENT_NAMES_DISPLAY (3)
        ]

        req = _make_request()
        with patch("app.api.routes.toolsets._check_user_is_admin", return_value=True), \
             patch("app.api.routes.toolsets._get_oauth_config_by_id", return_value={"_id": "oc-1"}), \
             patch("app.api.routes.toolsets._load_toolset_instances", return_value=instances):
            with pytest.raises(HTTPException) as exc:
                await delete_toolset_oauth_config("google", "oc-1", req, cs)
            assert exc.value.status_code == 409
            assert "2 more" in exc.value.detail


class TestListToolsetOAuthConfigsNonAdmin:
    """Cover line 2451: non-admin listing OAuth configs."""

    @pytest.mark.asyncio
    async def test_non_admin_sees_basic_metadata(self) -> None:
        from app.api.routes.toolsets import list_toolset_oauth_configs
        cs = AsyncMock()
        configs = [
            {"_id": "oc-1", "orgId": "o1", "config": {"clientId": "cid", "clientSecret": "secret"}}
        ]

        async def config_side_effect(path, default=None, use_cache=True, raise_on_error=False):
            if "oauths/" in path:
                return configs
            return default

        cs.get_config = AsyncMock(side_effect=config_side_effect)
        bridge_cas(cs)
        req = _make_request()

        with patch("app.api.routes.toolsets._check_user_is_admin", return_value=False):
            result = await list_toolset_oauth_configs("google", req, cs)
            assert result["status"] == "success"
            # Non-admin should not see config fields
            for cfg in result["oauthConfigs"]:
                assert "clientSecret" not in cfg

    @pytest.mark.asyncio
    async def test_admin_sees_secret_fields_masked(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HIDE_SECRET_CONFIG", "true")
        from app.api.routes.toolsets import list_toolset_oauth_configs
        from app.edition_config import REDACTED_PLACEHOLDER
        cs = AsyncMock()
        configs = [
            {"_id": "oc-1", "orgId": "o1", "config": {"clientId": "cid", "clientSecret": "secret"}}
        ]

        async def config_side_effect(path, default=None, use_cache=True, **_kwargs):
            if "oauths/" in path:
                return configs
            return default

        cs.get_config = AsyncMock(side_effect=config_side_effect)
        bridge_cas(cs)
        req = _make_request()

        with patch("app.api.routes.toolsets._check_user_is_admin", return_value=True):
            result = await list_toolset_oauth_configs("google", req, cs)
            assert result["status"] == "success"
            assert result["oauthConfigs"][0]["clientSecret"] == REDACTED_PLACEHOLDER
            assert result["oauthConfigs"][0]["clientSecretSet"] is True

# =============================================================================
# Merged from test_toolsets_full_coverage.py
# =============================================================================

class TestGetUserContextFullCoverage:
    def test_from_state(self) -> None:
        from app.api.routes.toolsets import _get_user_context
        request = MagicMock()
        request.state.user = {"userId": "u1", "orgId": "o1"}
        request.headers = {}
        ctx = _get_user_context(request)
        assert ctx["user_id"] == "u1"
        assert ctx["org_id"] == "o1"

    def test_headers_are_ignored(self) -> None:
        from app.api.routes.toolsets import _get_user_context
        request = MagicMock()
        request.state.user = {}
        request.headers = {"X-User-Id": "u2", "X-Organization-Id": "o2"}
        with pytest.raises(HTTPException) as exc:
            _get_user_context(request)
        assert exc.value.status_code == 401

    def test_missing_user_id_raises(self) -> None:
        from app.api.routes.toolsets import _get_user_context
        request = MagicMock()
        request.state.user = {}
        request.headers = {}
        with pytest.raises(HTTPException) as exc:
            _get_user_context(request)
        assert exc.value.status_code == 401


class TestGetRegistryFullCoverage:
    def test_success(self) -> None:
        from app.api.routes.toolsets import _get_registry
        request = MagicMock()
        request.app.state.toolset_registry = MagicMock()
        result = _get_registry(request)
        assert result is not None

    def test_not_initialized_raises(self) -> None:
        from app.api.routes.toolsets import _get_registry
        request = MagicMock()
        request.app.state.toolset_registry = None
        with pytest.raises(HTTPException) as exc:
            _get_registry(request)
        assert exc.value.status_code == 500


class TestGetGraphProviderFullCoverage:
    def test_success(self) -> None:
        from app.api.routes.toolsets import _get_graph_provider
        request = MagicMock()
        request.app.state.graph_provider = MagicMock()
        result = _get_graph_provider(request)
        assert result is not None

    def test_not_initialized_raises(self) -> None:
        from app.api.routes.toolsets import _get_graph_provider
        request = MagicMock()
        request.app.state.graph_provider = None
        with pytest.raises(HTTPException) as exc:
            _get_graph_provider(request)
        assert exc.value.status_code == 500


class TestGetToolsetMetadataFullCoverage:
    def test_success(self) -> None:
        from app.api.routes.toolsets import _get_toolset_metadata
        registry = MagicMock()
        registry.get_toolset_metadata.return_value = {"display_name": "Jira", "isInternal": False}
        result = _get_toolset_metadata(registry, "jira")
        assert result["display_name"] == "Jira"

    def test_empty_type_raises(self) -> None:
        from app.api.routes.toolsets import _get_toolset_metadata
        registry = MagicMock()
        with pytest.raises(HTTPException) as exc:
            _get_toolset_metadata(registry, "")
        assert exc.value.status_code == 400

    def test_not_found_raises(self) -> None:
        from app.api.routes.toolsets import ToolsetNotFoundError, _get_toolset_metadata
        registry = MagicMock()
        registry.get_toolset_metadata.return_value = None
        with pytest.raises(ToolsetNotFoundError):
            _get_toolset_metadata(registry, "nonexistent")

    def test_internal_toolset_raises(self) -> None:
        from app.api.routes.toolsets import ToolsetNotFoundError, _get_toolset_metadata
        registry = MagicMock()
        registry.get_toolset_metadata.return_value = {"isInternal": True}
        with pytest.raises(ToolsetNotFoundError):
            _get_toolset_metadata(registry, "internal_tool")


class TestPathHelpers:
    def test_get_instances_path(self) -> None:
        from app.api.routes.toolsets import _get_instances_path
        result = _get_instances_path("org1")
        assert isinstance(result, str)

    def test_get_user_auth_path(self) -> None:
        from app.api.routes.toolsets import _get_user_auth_path
        result = _get_user_auth_path("inst1", "user1")
        assert "inst1" in result
        assert "user1" in result

    def test_get_instance_users_prefix(self) -> None:
        from app.api.routes.toolsets import _get_instance_users_prefix
        result = _get_instance_users_prefix("inst1")
        assert result.endswith("/")

    def test_get_toolset_oauth_config_path(self) -> None:
        from app.api.routes.toolsets import _get_toolset_oauth_config_path
        result = _get_toolset_oauth_config_path("JIRA")
        assert "jira" in result

    def test_generate_instance_id(self) -> None:
        from app.api.routes.toolsets import _generate_instance_id
        result = _generate_instance_id()
        uuid.UUID(result)

    def test_generate_oauth_config_id(self) -> None:
        from app.api.routes.toolsets import _generate_oauth_config_id
        result = _generate_oauth_config_id()
        uuid.UUID(result)


class TestLoadToolsetInstancesFullCoverage:
    @pytest.mark.asyncio
    async def test_success(self) -> None:
        from app.api.routes.toolsets import _load_toolset_instances
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=[{"_id": "i1", "orgId": "org1"}])
        bridge_cas(cs)
        result = await _load_toolset_instances("org1", cs)
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_exception_raises(self) -> None:
        from app.api.routes.toolsets import _load_toolset_instances
        cs = AsyncMock()
        cs.get_config = AsyncMock(side_effect=RuntimeError("etcd down"))
        bridge_cas(cs)
        with pytest.raises(HTTPException) as exc:
            await _load_toolset_instances("org1", cs)
        assert exc.value.status_code == 500


class TestApplyTenantToMicrosoftOAuthUrlFullCoverage:
    def test_non_microsoft_url_unchanged(self) -> None:
        from app.api.routes.toolsets import _apply_tenant_to_microsoft_oauth_url
        url = "https://accounts.google.com/oauth2/authorize"
        assert _apply_tenant_to_microsoft_oauth_url(url, "tenant1") == url

    def test_empty_url(self) -> None:
        from app.api.routes.toolsets import _apply_tenant_to_microsoft_oauth_url
        assert _apply_tenant_to_microsoft_oauth_url("", "tenant1") == ""

    def test_common_tenant_no_change(self) -> None:
        from app.api.routes.toolsets import _apply_tenant_to_microsoft_oauth_url
        url = "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"
        assert _apply_tenant_to_microsoft_oauth_url(url, "common") == url

    def test_blank_tenant_no_change(self) -> None:
        from app.api.routes.toolsets import _apply_tenant_to_microsoft_oauth_url
        url = "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"
        assert _apply_tenant_to_microsoft_oauth_url(url, "") == url

    def test_replaces_tenant(self) -> None:
        from app.api.routes.toolsets import _apply_tenant_to_microsoft_oauth_url
        url = "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"
        result = _apply_tenant_to_microsoft_oauth_url(url, "my-tenant-id")
        assert "my-tenant-id" in result
        assert "common" not in result


class TestGetOAuthConfigFromRegistryFullCoverage:
    def test_success(self) -> None:
        from app.api.routes.toolsets import _get_oauth_config_from_registry
        registry = MagicMock()
        mock_config = MagicMock()
        mock_config.authorize_url = "https://auth.example.com"
        mock_config.token_url = "https://token.example.com"
        registry.get_toolset_metadata.return_value = {
            "config": {"_oauth_configs": {"OAUTH": mock_config}}
        }
        result = _get_oauth_config_from_registry("jira", registry)
        assert result is mock_config

    def test_not_found(self) -> None:
        from app.api.routes.toolsets import (
            ToolsetNotFoundError,
            _get_oauth_config_from_registry,
        )
        registry = MagicMock()
        registry.get_toolset_metadata.return_value = None
        with pytest.raises(ToolsetNotFoundError):
            _get_oauth_config_from_registry("jira", registry)

    def test_no_oauth_config(self) -> None:
        from app.api.routes.toolsets import (
            OAuthConfigError,
            _get_oauth_config_from_registry,
        )
        registry = MagicMock()
        registry.get_toolset_metadata.return_value = {"config": {"_oauth_configs": {}}}
        with pytest.raises(OAuthConfigError):
            _get_oauth_config_from_registry("jira", registry)

    def test_incomplete_oauth_config(self) -> None:
        from app.api.routes.toolsets import (
            OAuthConfigError,
            _get_oauth_config_from_registry,
        )
        registry = MagicMock()
        mock_config = MagicMock(spec=[])
        registry.get_toolset_metadata.return_value = {
            "config": {"_oauth_configs": {"OAUTH": mock_config}}
        }
        with pytest.raises(OAuthConfigError):
            _get_oauth_config_from_registry("jira", registry)


class TestFormatToolsetDataFullCoverage:
    def test_without_tools(self) -> None:
        from app.api.routes.toolsets import _format_toolset_data
        metadata = {"display_name": "Jira", "description": "Track issues", "tools": [{"name": "search"}]}
        result = _format_toolset_data("jira", metadata)
        assert result["name"] == "jira"
        assert result["toolCount"] == 1
        assert "tools" not in result

    def test_with_tools(self) -> None:
        from app.api.routes.toolsets import _format_toolset_data
        metadata = {
            "display_name": "Jira",
            "description": "Track issues",
            "tools": [{"name": "search", "description": "Search issues", "parameters": [], "returns": None, "tags": []}],
        }
        result = _format_toolset_data("jira", metadata, include_tools=True)
        assert len(result["tools"]) == 1
        assert result["tools"][0]["fullName"] == "jira.search"


class TestGetOAuthConfigsForTypeFullCoverage:
    @pytest.mark.asyncio
    async def test_success(self) -> None:
        from app.api.routes.toolsets import _get_oauth_configs_for_type
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=[{"_id": "cfg1"}])
        bridge_cas(cs)
        result = await _get_oauth_configs_for_type("jira", cs)
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_non_list_returns_empty(self) -> None:
        from app.api.routes.toolsets import _get_oauth_configs_for_type
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value="not a list")
        bridge_cas(cs)
        result = await _get_oauth_configs_for_type("jira", cs)
        assert result == []

    @pytest.mark.asyncio
    async def test_an_exception_is_not_read_as_no_apps(self) -> None:
        from app.api.routes.toolsets import _get_oauth_configs_for_type
        cs = AsyncMock()
        cs.get_config = AsyncMock(side_effect=Exception("fail"))
        bridge_cas(cs)
        with pytest.raises(Exception, match="fail"):  # a store error is not "no apps stored"
            await _get_oauth_configs_for_type("jira", cs)


class TestBuildOAuthConfigFullCoverage:
    @pytest.mark.asyncio
    async def test_missing_client_id_raises(self) -> None:
        from app.api.routes.toolsets import InvalidAuthConfigError, _build_oauth_config
        with pytest.raises(InvalidAuthConfigError):
            await _build_oauth_config({}, "jira", MagicMock())

    @pytest.mark.asyncio
    async def test_success(self) -> None:
        from app.api.routes.toolsets import _build_oauth_config
        registry = MagicMock()
        mock_oauth = MagicMock()
        mock_oauth.redirect_uri = "/callback"
        mock_oauth.authorize_url = "https://auth.example.com"
        mock_oauth.token_url = "https://token.example.com"
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = ["read"]
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = None
        mock_oauth.token_access_type = None
        mock_oauth.scope_parameter_name = "scope"
        mock_oauth.token_response_path = None

        registry.get_toolset_metadata.return_value = {
            "config": {"_oauth_configs": {"OAUTH": mock_oauth}}
        }
        auth_config = {"clientId": "cid", "clientSecret": "cs"}
        result = await _build_oauth_config(auth_config, "jira", registry)
        assert result["clientId"] == "cid"
        assert result["clientSecret"] == "cs"

    @pytest.mark.asyncio
    async def test_with_tenant_id(self) -> None:
        from app.api.routes.toolsets import _build_oauth_config
        registry = MagicMock()
        mock_oauth = MagicMock()
        mock_oauth.redirect_uri = "/callback"
        mock_oauth.authorize_url = "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"
        mock_oauth.token_url = "https://login.microsoftonline.com/common/oauth2/v2.0/token"
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = ["read"]
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = None
        mock_oauth.token_access_type = None
        mock_oauth.scope_parameter_name = "scope"
        mock_oauth.token_response_path = None

        registry.get_toolset_metadata.return_value = {
            "config": {"_oauth_configs": {"OAUTH": mock_oauth}}
        }
        auth_config = {"clientId": "cid", "clientSecret": "cs", "tenantId": "my-tenant"}
        result = await _build_oauth_config(auth_config, "microsoft", registry)
        assert result["tenantId"] == "my-tenant"
        assert "my-tenant" in result["authorizeUrl"]

    @pytest.mark.asyncio
    async def test_with_additional_params(self) -> None:
        from app.api.routes.toolsets import _build_oauth_config
        registry = MagicMock()
        mock_oauth = MagicMock()
        mock_oauth.redirect_uri = "/cb"
        mock_oauth.authorize_url = "https://auth.com"
        mock_oauth.token_url = "https://token.com"
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = []
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = {"extra": "value"}
        mock_oauth.token_access_type = "offline"
        mock_oauth.scope_parameter_name = "scope"
        mock_oauth.token_response_path = "data.access_token"

        registry.get_toolset_metadata.return_value = {
            "config": {"_oauth_configs": {"OAUTH": mock_oauth}}
        }
        auth_config = {"clientId": "cid", "clientSecret": "cs"}
        result = await _build_oauth_config(auth_config, "google", registry)
        assert result["additionalParams"] == {"extra": "value"}
        assert result["tokenAccessType"] == "offline"
        assert result["tokenResponsePath"] == "data.access_token"


class TestCreateOrUpdateToolsetOAuthConfigFullCoverage:
    @pytest.mark.asyncio
    async def test_update_existing(self) -> None:
        from app.api.routes.toolsets import _create_or_update_toolset_oauth_config
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=[
            {"_id": "cfg-1", "orgId": "org1", "config": {"clientId": "old"}}
        ])
        bridge_cas(cs)
        cs.set_config = AsyncMock()

        with patch("app.api.routes.toolsets._prepare_toolset_auth_config", new_callable=AsyncMock, return_value={"clientId": "new", "clientSecret": "cs"}):
            result = await _create_or_update_toolset_oauth_config(
                "jira", {"clientId": "new"}, "Jira Instance", "u1", "org1",
                cs, MagicMock(), "http://localhost", oauth_config_id="cfg-1"
            )
            assert result == "cfg-1"

    @pytest.mark.asyncio
    async def test_create_new(self) -> None:
        from app.api.routes.toolsets import _create_or_update_toolset_oauth_config
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=[])
        bridge_cas(cs)
        cs.set_config = AsyncMock()

        with patch("app.api.routes.toolsets._prepare_toolset_auth_config", new_callable=AsyncMock, return_value={"clientId": "new"}):
            result = await _create_or_update_toolset_oauth_config(
                "jira", {"clientId": "new"}, "Jira", "u1", "org1",
                cs, MagicMock(), "http://localhost"
            )
            assert result is not None

    @pytest.mark.asyncio
    async def test_exception_raises_500(self) -> None:
        from app.api.routes.toolsets import _create_or_update_toolset_oauth_config
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value=[])
        bridge_cas(cs)

        with patch("app.api.routes.toolsets._prepare_toolset_auth_config", new_callable=AsyncMock, side_effect=Exception("fail")), \
             pytest.raises(HTTPException) as exc:
            await _create_or_update_toolset_oauth_config(
                "jira", {}, "Jira", "u1", "org1", cs, MagicMock(), "http://localhost"
            )
        assert (exc.value.status_code, exc.value.__cause__ is not None) == (500, True)


class TestPrepareToolsetAuthConfigFullCoverage:
    @pytest.mark.asyncio
    async def test_non_oauth_returns_as_is(self) -> None:
        from app.api.routes.toolsets import _prepare_toolset_auth_config
        result = await _prepare_toolset_auth_config(
            {"type": "API_KEY", "key": "abc"}, "jira", MagicMock(), MagicMock()
        )
        assert result["type"] == "API_KEY"

    @pytest.mark.asyncio
    async def test_oauth_enriches(self) -> None:
        from app.api.routes.toolsets import _prepare_toolset_auth_config
        registry = MagicMock()
        mock_oauth = MagicMock()
        mock_oauth.redirect_uri = "/callback"
        mock_oauth.authorize_url = "https://auth.com"
        mock_oauth.token_url = "https://token.com"
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = ["read"]
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = None
        mock_oauth.token_access_type = None
        mock_oauth.scope_parameter_name = "scope"
        mock_oauth.token_response_path = None

        registry.get_toolset_metadata.return_value = {
            "config": {"_oauth_configs": {"OAUTH": mock_oauth}}
        }
        cs = AsyncMock()
        result = await _prepare_toolset_auth_config(
            {"type": "OAUTH"}, "jira", registry, cs, "http://localhost:3000"
        )
        assert "authorizeUrl" in result
        assert "redirectUri" in result

    @pytest.mark.asyncio
    async def test_oauth_without_base_url_uses_fallback(self) -> None:
        from app.api.routes.toolsets import _prepare_toolset_auth_config
        registry = MagicMock()
        mock_oauth = MagicMock()
        mock_oauth.redirect_uri = "/callback"
        mock_oauth.authorize_url = "https://auth.com"
        mock_oauth.token_url = "https://token.com"
        mock_scopes = MagicMock()
        mock_scopes.get_scopes_for_type.return_value = []
        mock_oauth.scopes = mock_scopes
        mock_oauth.additional_params = None
        mock_oauth.token_access_type = None
        mock_oauth.scope_parameter_name = "scope"
        mock_oauth.token_response_path = None

        registry.get_toolset_metadata.return_value = {
            "config": {"_oauth_configs": {"OAUTH": mock_oauth}}
        }
        cs = AsyncMock()
        cs.get_config = AsyncMock(return_value={"frontend": {"publicEndpoint": "https://app.example.com"}})
        bridge_cas(cs)
        result = await _prepare_toolset_auth_config(
            {"type": "OAUTH"}, "jira", registry, cs
        )
        assert urlparse(result["redirectUri"]).hostname == "app.example.com"


class TestAgentScopedToolsets:
    @pytest.fixture(autouse=True)
    def _caller_administers_the_org(self) -> Iterator[AsyncMock]:
        yield from caller_administers_the_org()

    def test_get_agent_auth_path(self) -> None:
        from app.api.routes.toolsets import _get_agent_auth_path
        assert _get_agent_auth_path("inst-1", "agent-1") == "/services/toolsets/inst-1/agent-1"

    def test_encode_decode_state_with_instance_for_agent_flow(self) -> None:
        from app.api.routes.toolsets import (
            _decode_state_with_instance,
            _encode_state_with_instance,
        )

        encoded = _encode_state_with_instance("orig-state", "inst-1", "agent-1", is_agent=True)
        decoded = _decode_state_with_instance(encoded)

        assert decoded["state"] == "orig-state"
        assert decoded["instance_id"] == "inst-1"
        assert decoded["user_id"] == "agent-1"
        assert decoded["is_agent"] is True

    @pytest.mark.asyncio
    async def test_get_agent_toolsets_builds_response_with_agent_auth_fetcher(self) -> None:
        from app.api.routes.toolsets import get_agent_toolsets

        request = _make_request()
        request.app.state.toolset_registry = _make_registry("jira")
        config_service = AsyncMock()
        expected = {"status": "success", "toolsets": [], "pagination": {}, "filterCounts": {}}

        agent_doc = {"_key": "a1", "can_edit": True}
        with patch(
            "app.api.routes.toolsets._resolve_agent_with_permission",
            new_callable=AsyncMock,
            return_value=agent_doc,
        ), \
             patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._build_toolsets_list_response", new_callable=AsyncMock, return_value=expected) as mock_build:
            result = await get_agent_toolsets("a1", request, config_service=config_service)

        assert result == expected
        assert mock_build.await_args.kwargs["expose_non_oauth_auth"] is True
        fetch_auth_fn = mock_build.await_args.kwargs["fetch_auth_for_instance"]
        config_service.get_config = AsyncMock(return_value={"isAuthenticated": True})
        bridge_cas(config_service)
        await fetch_auth_fn("inst-99")
        config_service.get_config.assert_awaited_with("/services/toolsets/inst-99/a1", default=None)

    @pytest.mark.asyncio
    async def test_get_agent_toolsets_view_only_does_not_expose_auth_fields(self) -> None:
        from app.api.routes.toolsets import get_agent_toolsets

        request = _make_request()
        request.app.state.toolset_registry = _make_registry("jira")
        config_service = AsyncMock()
        expected = {"status": "success", "toolsets": [], "pagination": {}, "filterCounts": {}}

        agent_doc = {"_key": "a1", "can_edit": False}
        with patch(
            "app.api.routes.toolsets._resolve_agent_with_permission",
            new_callable=AsyncMock,
            return_value=agent_doc,
        ), \
             patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._build_toolsets_list_response", new_callable=AsyncMock, return_value=expected) as mock_build:
            result = await get_agent_toolsets("a1", request, config_service=config_service)

        assert result == expected
        assert mock_build.await_args.kwargs["expose_non_oauth_auth"] is False

    @pytest.mark.asyncio
    async def test_authenticate_agent_toolset_rejects_oauth_instances(self) -> None:
        from app.api.routes.toolsets import authenticate_agent_toolset

        request = _make_request(body_dict={"auth": {"apiToken": "x"}})
        config_service = AsyncMock()
        instances = [{"_id": "i1", "orgId": "o1", "toolsetType": "google", "authType": "OAUTH"}]

        with patch("app.api.routes.toolsets._require_agent_edit_access", new_callable=AsyncMock, return_value={"_key": "a1"}), \
             patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._load_toolset_instances", new_callable=AsyncMock, return_value=instances):
            with pytest.raises(HTTPException) as exc:
                await authenticate_agent_toolset("a1", "i1", request, config_service=config_service)
        assert exc.value.status_code == 400

    # ------------------------------------------------------------------
    # _resolve_agent_with_permission
    # ------------------------------------------------------------------
    @pytest.mark.asyncio
    async def test_resolve_agent_user_not_found_raises_404(self) -> None:
        from app.api.routes.toolsets import _resolve_agent_with_permission

        request = _make_request()
        graph_provider = AsyncMock()
        graph_provider.get_user_by_user_id = AsyncMock(return_value=None)

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._get_graph_provider", return_value=graph_provider):
            with pytest.raises(HTTPException) as exc:
                await _resolve_agent_with_permission("a1", request)
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_resolve_agent_malformed_user_raises_500(self) -> None:
        from app.api.routes.toolsets import _resolve_agent_with_permission

        request = _make_request()
        graph_provider = AsyncMock()
        graph_provider.get_user_by_user_id = AsyncMock(return_value={"email": "ann@acme.com"})

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._get_graph_provider", return_value=graph_provider):
            with pytest.raises(HTTPException) as exc:
                await _resolve_agent_with_permission("a1", request)
        assert exc.value.status_code == 500

    @pytest.mark.asyncio
    async def test_resolve_agent_no_permission_raises_404(self) -> None:
        from app.api.routes.toolsets import _resolve_agent_with_permission

        request = _make_request()
        graph_provider = AsyncMock()
        graph_provider.get_user_by_user_id = AsyncMock(return_value={"_key": "uk1"})
        graph_provider.check_agent_permission = AsyncMock(return_value=None)

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._get_graph_provider", return_value=graph_provider):
            with pytest.raises(HTTPException) as exc:
                await _resolve_agent_with_permission("a1", request)
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_resolve_agent_agent_doc_not_found_raises_404(self) -> None:
        from app.api.routes.toolsets import _resolve_agent_with_permission

        request = _make_request()
        graph_provider = AsyncMock()
        graph_provider.get_user_by_user_id = AsyncMock(return_value={"_key": "uk1"})
        graph_provider.check_agent_permission = AsyncMock(return_value={"can_edit": True})
        graph_provider.get_agent = AsyncMock(return_value=None)

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._get_graph_provider", return_value=graph_provider):
            with pytest.raises(HTTPException) as exc:
                await _resolve_agent_with_permission("a1", request)
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_resolve_agent_unexpected_exception_raises_500(self) -> None:
        from app.api.routes.toolsets import _resolve_agent_with_permission

        request = _make_request()
        graph_provider = AsyncMock()
        graph_provider.get_user_by_user_id = AsyncMock(return_value={"_key": "uk1"})
        graph_provider.check_agent_permission = AsyncMock(side_effect=RuntimeError("db down"))

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._get_graph_provider", return_value=graph_provider):
            with pytest.raises(HTTPException) as exc:
                await _resolve_agent_with_permission("a1", request)
        assert exc.value.status_code == 500

    @pytest.mark.asyncio
    async def test_a_failed_user_read_is_503_not_a_sign_out(self) -> None:
        """A 401 here would make the web app sign the person out."""
        from app.api.routes.toolsets import _resolve_agent_with_permission

        request = _make_request()
        graph_provider = AsyncMock()
        graph_provider.get_user_by_user_id = AsyncMock(side_effect=RuntimeError("db down"))

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._get_graph_provider", return_value=graph_provider):
            with pytest.raises(HTTPException) as exc:
                await _resolve_agent_with_permission("a1", request)
        assert exc.value.status_code == 503
        graph_provider.get_user_by_user_id.assert_awaited_once_with("u1", raise_on_error=True)

    @pytest.mark.asyncio
    async def test_resolve_agent_success_merges_perm(self) -> None:
        from app.api.routes.toolsets import _resolve_agent_with_permission

        request = _make_request()
        graph_provider = AsyncMock()
        graph_provider.get_user_by_user_id = AsyncMock(return_value={"_key": "uk1"})
        graph_provider.check_agent_permission = AsyncMock(return_value={"can_edit": True})
        graph_provider.get_agent = AsyncMock(return_value={"_key": "a1", "name": "Bot"})

        with patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._get_graph_provider", return_value=graph_provider):
            agent = await _resolve_agent_with_permission("a1", request)

        assert agent["name"] == "Bot"
        assert agent["can_edit"] is True

    # ------------------------------------------------------------------
    # _require_agent_edit_access
    # ------------------------------------------------------------------
    @pytest.mark.asyncio
    async def test_require_agent_edit_access_no_edit_raises_403(self) -> None:
        from app.api.routes.toolsets import _require_agent_edit_access

        request = _make_request()
        with patch(
            "app.api.routes.toolsets._resolve_agent_with_permission",
            new_callable=AsyncMock,
            return_value={"_key": "a1", "can_edit": False, "isServiceAccount": True},
        ):
            with pytest.raises(HTTPException) as exc:
                await _require_agent_edit_access("a1", request)
        assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_require_agent_edit_access_not_sa_raises_400(self) -> None:
        from app.api.routes.toolsets import _require_agent_edit_access

        request = _make_request()
        with patch(
            "app.api.routes.toolsets._resolve_agent_with_permission",
            new_callable=AsyncMock,
            return_value={"_key": "a1", "can_edit": True, "isServiceAccount": False},
        ):
            with pytest.raises(HTTPException) as exc:
                await _require_agent_edit_access("a1", request)
        assert exc.value.status_code == 400

    @pytest.mark.asyncio
    async def test_require_agent_edit_access_success_returns_agent(self) -> None:
        from app.api.routes.toolsets import _require_agent_edit_access

        request = _make_request()
        agent_doc = {"_key": "a1", "can_edit": True, "isServiceAccount": True}
        # An editor of the agent who is also an org admin: a build that keeps these credentials
        # admin-only asks, any other doesn't.
        with patch(
            "app.api.routes.toolsets._resolve_agent_with_permission",
            new_callable=AsyncMock,
            return_value=agent_doc,
        ), patch("app.api.routes.toolsets._check_user_is_admin", new_callable=AsyncMock, return_value=True):
            result = await _require_agent_edit_access("a1", request)
        assert result is agent_doc

    # ------------------------------------------------------------------
    # authenticate_agent_toolset – additional branches
    # ------------------------------------------------------------------
    @pytest.mark.asyncio
    async def test_authenticate_agent_toolset_instance_not_found(self) -> None:
        from app.api.routes.toolsets import authenticate_agent_toolset

        request = _make_request(body_dict={"auth": {"apiToken": "tok"}})
        config_service = AsyncMock()

        with patch("app.api.routes.toolsets._require_agent_edit_access", new_callable=AsyncMock, return_value={"_key": "a1"}), \
             patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._load_toolset_instances", new_callable=AsyncMock, return_value=[]):
            with pytest.raises(HTTPException) as exc:
                await authenticate_agent_toolset("a1", "no-such-instance", request, config_service=config_service)
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_authenticate_agent_toolset_missing_credentials_raises_400(self) -> None:
        from app.api.routes.toolsets import authenticate_agent_toolset

        request = _make_request(body_dict={})
        config_service = AsyncMock()
        instances = [{"_id": "i1", "orgId": "o1", "toolsetType": "jira", "authType": "API_TOKEN"}]

        with patch("app.api.routes.toolsets._require_agent_edit_access", new_callable=AsyncMock, return_value={"_key": "a1"}), \
             patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._load_toolset_instances", new_callable=AsyncMock, return_value=instances):
            with pytest.raises(HTTPException) as exc:
                await authenticate_agent_toolset("a1", "i1", request, config_service=config_service)
        assert exc.value.status_code == 400

    @pytest.mark.asyncio
    async def test_authenticate_agent_toolset_api_token_success(self) -> None:
        from app.api.routes.toolsets import authenticate_agent_toolset

        request = _make_request(body_dict={"auth": {"apiToken": "my-token"}})
        config_service = AsyncMock()
        config_service.set_config = AsyncMock()
        bridge_cas(config_service)
        instances = [{"_id": "i1", "orgId": "o1", "toolsetType": "jira", "authType": "API_TOKEN"}]

        with patch("app.api.routes.toolsets._require_agent_edit_access", new_callable=AsyncMock, return_value={"_key": "a1"}), \
             patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._load_toolset_instances", new_callable=AsyncMock, return_value=instances):
            result = await authenticate_agent_toolset("a1", "i1", request, config_service=config_service)

        assert result["status"] == "success"
        assert result["isAuthenticated"] is True
        config_service.set_config.assert_awaited_once()
        saved_path, saved_val = config_service.set_config.await_args[0]
        assert saved_path == "/services/toolsets/i1/a1"
        assert saved_val["agentKey"] == "a1"

    @pytest.mark.asyncio
    async def test_authenticate_agent_toolset_missing_api_token_field_raises(self) -> None:
        from app.api.routes.toolsets import (
            InvalidAuthConfigError,
            authenticate_agent_toolset,
        )

        request = _make_request(body_dict={"auth": {"apiToken": ""}})
        config_service = AsyncMock()
        instances = [{"_id": "i1", "orgId": "o1", "toolsetType": "jira", "authType": "API_TOKEN"}]

        with patch("app.api.routes.toolsets._require_agent_edit_access", new_callable=AsyncMock, return_value={"_key": "a1"}), \
             patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._load_toolset_instances", new_callable=AsyncMock, return_value=instances):
            with pytest.raises(InvalidAuthConfigError):
                await authenticate_agent_toolset("a1", "i1", request, config_service=config_service)

    @pytest.mark.asyncio
    async def test_authenticate_agent_toolset_missing_basic_auth_fields_raises(self) -> None:
        from app.api.routes.toolsets import (
            InvalidAuthConfigError,
            authenticate_agent_toolset,
        )

        request = _make_request(body_dict={"auth": {"username": "user", "password": ""}})
        config_service = AsyncMock()
        instances = [{"_id": "i1", "orgId": "o1", "toolsetType": "jira", "authType": "BASIC_AUTH"}]

        with patch("app.api.routes.toolsets._require_agent_edit_access", new_callable=AsyncMock, return_value={"_key": "a1"}), \
             patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._load_toolset_instances", new_callable=AsyncMock, return_value=instances):
            with pytest.raises(InvalidAuthConfigError):
                await authenticate_agent_toolset("a1", "i1", request, config_service=config_service)

    # ------------------------------------------------------------------
    # update_agent_toolset_credentials
    # ------------------------------------------------------------------
    @pytest.mark.asyncio
    async def test_update_agent_toolset_credentials_missing_auth_raises_400(self) -> None:
        from app.api.routes.toolsets import update_agent_toolset_credentials

        request = _make_request(body_dict={})
        config_service = AsyncMock()

        with patch("app.api.routes.toolsets._require_agent_edit_access", new_callable=AsyncMock, return_value={"_key": "a1"}):
            with pytest.raises(HTTPException) as exc:
                await update_agent_toolset_credentials("a1", "i1", request, config_service=config_service)
        assert exc.value.status_code == 400

    @pytest.mark.asyncio
    async def test_update_agent_toolset_credentials_no_existing_raises_404(self) -> None:
        from app.api.routes.toolsets import update_agent_toolset_credentials

        request = _make_request(body_dict={"auth": {"apiToken": "new-tok"}})
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=None)
        bridge_cas(config_service)

        with patch("app.api.routes.toolsets._require_agent_edit_access", new_callable=AsyncMock, return_value={"_key": "a1"}):
            with pytest.raises(HTTPException) as exc:
                await update_agent_toolset_credentials("a1", "i1", request, config_service=config_service)
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_update_agent_toolset_credentials_success(self) -> None:
        from app.api.routes.toolsets import update_agent_toolset_credentials

        request = _make_request(body_dict={"auth": {"apiToken": "new-tok"}})
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(
            return_value={"isAuthenticated": True, "auth": {"apiToken": "old-tok"}, "authType": "API_TOKEN"}
        )
        bridge_cas(config_service)
        config_service.set_config = AsyncMock()

        with patch("app.api.routes.toolsets._require_agent_edit_access", new_callable=AsyncMock, return_value={"_key": "a1"}):
            result = await update_agent_toolset_credentials("a1", "i1", request, config_service=config_service)

        assert result["status"] == "success"
        saved_val = config_service.set_config.await_args[0][1]
        assert saved_val["auth"]["apiToken"] == "new-tok"
        assert saved_val["agentKey"] == "a1"

    # ------------------------------------------------------------------
    # remove_agent_toolset_credentials
    # ------------------------------------------------------------------
    @pytest.mark.asyncio
    async def test_remove_agent_toolset_credentials_success(self) -> None:
        from app.api.routes.toolsets import remove_agent_toolset_credentials

        request = _make_request()
        config_service = AsyncMock()
        config_service.delete_config = AsyncMock()

        with patch("app.api.routes.toolsets._require_agent_edit_access", new_callable=AsyncMock, return_value={"_key": "a1"}), \
             patch("app.api.routes.toolsets.startup_service", MagicMock(), create=True):
            result = await remove_agent_toolset_credentials("a1", "i1", request, config_service=config_service)

        assert result["status"] == "success"
        config_service.delete_config.assert_awaited_with("/services/toolsets/i1/a1")

    # ------------------------------------------------------------------
    # reauthenticate_agent_toolset
    # ------------------------------------------------------------------
    @pytest.mark.asyncio
    async def test_reauthenticate_agent_toolset_instance_not_found_raises_404(self) -> None:
        from app.api.routes.toolsets import reauthenticate_agent_toolset

        request = _make_request()
        config_service = AsyncMock()

        with patch("app.api.routes.toolsets._require_agent_edit_access", new_callable=AsyncMock, return_value={"_key": "a1"}), \
             patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._load_toolset_instances", new_callable=AsyncMock, return_value=[]):
            with pytest.raises(HTTPException) as exc:
                await reauthenticate_agent_toolset("a1", "no-instance", request, config_service=config_service)
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_reauthenticate_agent_toolset_success(self) -> None:
        from app.api.routes.toolsets import reauthenticate_agent_toolset

        request = _make_request()
        config_service = AsyncMock()
        config_service.delete_config = AsyncMock()
        instances = [{"_id": "i1", "orgId": "o1", "toolsetType": "jira", "authType": "OAUTH"}]

        with patch("app.api.routes.toolsets._require_agent_edit_access", new_callable=AsyncMock, return_value={"_key": "a1"}), \
             patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._load_toolset_instances", new_callable=AsyncMock, return_value=instances):
            result = await reauthenticate_agent_toolset("a1", "i1", request, config_service=config_service)

        assert result["status"] == "success"
        config_service.delete_config.assert_awaited_with("/services/toolsets/i1/a1")

    # ------------------------------------------------------------------
    # get_agent_toolset_oauth_url
    # ------------------------------------------------------------------
    @pytest.mark.asyncio
    async def test_get_agent_toolset_oauth_url_instance_not_found_raises_404(self) -> None:
        from app.api.routes.toolsets import get_agent_toolset_oauth_url

        request = _make_request()
        config_service = AsyncMock()

        with patch("app.api.routes.toolsets._require_agent_edit_access", new_callable=AsyncMock, return_value={"_key": "a1"}), \
             patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._load_toolset_instances", new_callable=AsyncMock, return_value=[]):
            with pytest.raises(HTTPException) as exc:
                await get_agent_toolset_oauth_url("a1", "missing", request, config_service=config_service)
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_get_agent_toolset_oauth_url_non_oauth_instance_raises(self) -> None:
        from app.api.routes.toolsets import (
            OAuthConfigError,
            get_agent_toolset_oauth_url,
        )

        request = _make_request()
        config_service = AsyncMock()
        instances = [{"_id": "i1", "orgId": "o1", "toolsetType": "jira", "authType": "API_TOKEN"}]

        with patch("app.api.routes.toolsets._require_agent_edit_access", new_callable=AsyncMock, return_value={"_key": "a1"}), \
             patch("app.api.routes.toolsets._get_user_context", return_value={"user_id": "u1", "org_id": "o1"}), \
             patch("app.api.routes.toolsets._load_toolset_instances", new_callable=AsyncMock, return_value=instances):
            with pytest.raises(OAuthConfigError):
                await get_agent_toolset_oauth_url("a1", "i1", request, config_service=config_service)

    # ------------------------------------------------------------------
    # _build_toolsets_list_response — empty-instances fast path
    # ------------------------------------------------------------------
    @pytest.mark.asyncio
    async def test_build_toolsets_list_response_no_instances_no_registry(self) -> None:
        from app.api.routes.toolsets import _build_toolsets_list_response

        request = _make_request()
        request.app.state.toolset_registry = _make_registry("jira")
        config_service = AsyncMock()

        with patch("app.api.routes.toolsets._load_toolset_instances", new_callable=AsyncMock, return_value=[]):
            result = await _build_toolsets_list_response(
                request=request,
                org_id="o1",
                config_service=config_service,
                search=None,
                page=1,
                limit=20,
                include_registry=False,
                fetch_auth_for_instance=AsyncMock(return_value=None),
            )

        assert result["status"] == "success"
        assert result["toolsets"] == []

    @pytest.mark.asyncio
    async def test_build_toolsets_list_response_with_authenticated_instance(self) -> None:
        from app.api.routes.toolsets import _build_toolsets_list_response

        request = _make_request()
        request.app.state.toolset_registry = _make_registry("jira", supported_auth=["API_TOKEN"])
        config_service = AsyncMock()
        instances = [
            {"_id": "i1", "orgId": "o1", "toolsetType": "jira", "authType": "API_TOKEN",
             "instanceName": "My Jira"}
        ]

        with patch("app.api.routes.toolsets._load_toolset_instances", new_callable=AsyncMock, return_value=instances):
            result = await _build_toolsets_list_response(
                request=request,
                org_id="o1",
                config_service=config_service,
                search=None,
                page=1,
                limit=20,
                include_registry=False,
                fetch_auth_for_instance=AsyncMock(return_value={"isAuthenticated": True}),
                include_has_credentials=True,
            )

        assert result["status"] == "success"
        assert len(result["toolsets"]) == 1
        ts = result["toolsets"][0]
        assert ts["instanceId"] == "i1"
        assert ts["isAuthenticated"] is True
        assert ts["isConfigured"] is True
        assert "hasCredentials" in ts
        assert result["filterCounts"]["authenticated"] == 1
        assert result["filterCounts"]["notAuthenticated"] == 0


    @pytest.mark.asyncio
    async def test_build_toolsets_list_response_with_none_authtype_instance(self) -> None:
        """NONE-auth instances are authenticated without credential records."""
        from app.api.routes.toolsets import _build_toolsets_list_response

        request = _make_request()
        request.app.state.toolset_registry = _make_registry("calculator", supported_auth=["NONE"])
        config_service = AsyncMock()
        instances = [
            {
                "_id": "i1",
                "orgId": "o1",
                "toolsetType": "calculator",
                "authType": "NONE",
                "instanceName": "Calculator",
            }
        ]

        with patch(
            "app.api.routes.toolsets._load_toolset_instances",
            new_callable=AsyncMock,
            return_value=instances,
        ):
            result = await _build_toolsets_list_response(
                request=request,
                org_id="o1",
                config_service=config_service,
                search=None,
                page=1,
                limit=20,
                include_registry=False,
                fetch_auth_for_instance=AsyncMock(return_value=None),
                include_has_credentials=True,
            )

        assert result["status"] == "success"
        assert len(result["toolsets"]) == 1
        toolset = result["toolsets"][0]
        assert toolset["instanceId"] == "i1"
        assert toolset["isAuthenticated"] is True
        assert toolset["isConfigured"] is True
        assert toolset["hasCredentials"] is False
        assert result["filterCounts"]["authenticated"] == 1
        assert result["filterCounts"]["notAuthenticated"] == 0



class TestGetAuthenticatedToolsets:
    """Tests for get_authenticated_toolsets helper method."""

    @pytest.mark.asyncio
    async def test_returns_empty_list_when_no_instances(self) -> None:
        """Should return empty list when no toolset instances exist."""
        from app.api.routes.toolsets import get_authenticated_toolsets

        config_service = AsyncMock()
        config_service.get_config.return_value = []
        registry = MagicMock()

        result, _auth = await get_authenticated_toolsets("u1", "o1", config_service, registry)
        assert result == []

    @pytest.mark.asyncio
    async def test_returns_empty_list_when_instances_load_fails(self) -> None:
        """Should return empty list when loading instances raises exception."""
        from app.api.routes.toolsets import get_authenticated_toolsets

        config_service = AsyncMock()
        config_service.get_config.side_effect = Exception("etcd error")
        registry = MagicMock()

        result, _auth = await get_authenticated_toolsets("u1", "o1", config_service, registry)
        assert result == []

    @pytest.mark.asyncio
    async def test_filters_by_org_id(self) -> None:
        """Should only return instances matching the org_id."""
        from app.api.routes.toolsets import get_authenticated_toolsets

        config_service = AsyncMock()
        instances = [
            {"_id": "inst1", "orgId": "o1", "toolsetType": "jira"},
            {"_id": "inst2", "orgId": "o2", "toolsetType": "confluence"},
        ]

        async def mock_get_config(path, default=None, **_kwargs):
            if "toolset-instances" in path:
                return instances
            # Auth path - only inst1 is authenticated
            if "inst1" in path:
                return {"isAuthenticated": True}
            return None

        config_service.get_config = mock_get_config
        bridge_cas(config_service)
        registry = MagicMock()
        registry.get_toolset_metadata.return_value = {
            "display_name": "Jira",
            "description": "Issue tracker",
            "icon_path": "/icons/jira.png",
            "category": "app",
            "tools": []
        }

        result, _auth = await get_authenticated_toolsets("u1", "o1", config_service, registry)
        assert len(result) == 1
        assert result[0]["instanceId"] == "inst1"

    @pytest.mark.asyncio
    async def test_only_includes_authenticated_toolsets(self) -> None:
        """Should only return toolsets where user has authenticated."""
        from app.api.routes.toolsets import get_authenticated_toolsets

        config_service = AsyncMock()
        instances = [
            {"_id": "inst1", "orgId": "o1", "toolsetType": "jira"},
            {"_id": "inst2", "orgId": "o1", "toolsetType": "confluence"},
            {"_id": "inst3", "orgId": "o1", "toolsetType": "slack"},
        ]

        async def mock_get_config(path, default=None, **_kwargs):
            if "toolset-instances" in path:
                return instances
            # Only inst1 and inst3 are authenticated
            if "inst1" in path:
                return {"isAuthenticated": True}
            if "inst2" in path:
                return {"isAuthenticated": False}
            if "inst3" in path:
                return {"isAuthenticated": True}
            return None

        config_service.get_config = mock_get_config
        bridge_cas(config_service)
        registry = MagicMock()
        registry.get_toolset_metadata.return_value = {
            "display_name": "Test",
            "tools": []
        }

        result, _auth = await get_authenticated_toolsets("u1", "o1", config_service, registry)
        assert len(result) == 2
        instance_ids = [t["instanceId"] for t in result]
        assert "inst1" in instance_ids
        assert "inst3" in instance_ids
        assert "inst2" not in instance_ids

    @pytest.mark.asyncio
    async def test_includes_tools_metadata(self) -> None:
        """Should include full tool metadata from registry."""
        from app.api.routes.toolsets import get_authenticated_toolsets

        config_service = AsyncMock()
        instances = [{"_id": "inst1", "orgId": "o1", "toolsetType": "jira"}]

        async def mock_get_config(path, default=None, **_kwargs):
            if "toolset-instances" in path:
                return instances
            if "inst1" in path:
                return {"isAuthenticated": True}
            return None

        config_service.get_config = mock_get_config
        bridge_cas(config_service)
        registry = MagicMock()
        registry.get_toolset_metadata.return_value = {
            "display_name": "Jira",
            "description": "Issue tracking",
            "icon_path": "/icons/jira.png",
            "category": "productivity",
            "tools": [
                {"name": "search", "description": "Search issues"},
                {"name": "create", "description": "Create issue"},
            ]
        }

        result, _auth = await get_authenticated_toolsets("u1", "o1", config_service, registry)
        assert len(result) == 1
        assert result[0]["toolCount"] == 2
        assert len(result[0]["tools"]) == 2
        assert result[0]["tools"][0]["fullName"] == "jira.search"
        assert result[0]["tools"][1]["fullName"] == "jira.create"
        assert result[0]["tools"][0]["toolsetName"] == "jira"

    @pytest.mark.asyncio
    async def test_handles_missing_metadata_gracefully(self) -> None:
        """Should handle missing metadata without crashing."""
        from app.api.routes.toolsets import get_authenticated_toolsets

        config_service = AsyncMock()
        instances = [{"_id": "inst1", "orgId": "o1", "toolsetType": "unknown"}]

        async def mock_get_config(path, default=None, **_kwargs):
            if "toolset-instances" in path:
                return instances
            if "inst1" in path:
                return {"isAuthenticated": True}
            return None

        config_service.get_config = mock_get_config
        bridge_cas(config_service)
        registry = MagicMock()
        registry.get_toolset_metadata.return_value = None

        result, _auth = await get_authenticated_toolsets("u1", "o1", config_service, registry)
        assert len(result) == 1
        assert result[0]["displayName"] == "unknown"
        assert result[0]["tools"] == []

    @pytest.mark.asyncio
    async def test_returns_all_required_fields(self) -> None:
        """Should return all required fields in response."""
        from app.api.routes.toolsets import get_authenticated_toolsets

        config_service = AsyncMock()
        instances = [{
            "_id": "inst1",
            "orgId": "o1",
            "toolsetType": "jira",
            "instanceName": "My Jira",
            "authType": "OAUTH",
            "createdAtTimestamp": 1234567890,
            "updatedAtTimestamp": 1234567900,
        }]

        async def mock_get_config(path, default=None, **_kwargs):
            if "toolset-instances" in path:
                return instances
            return {"isAuthenticated": True}

        config_service.get_config = mock_get_config
        bridge_cas(config_service)
        registry = MagicMock()
        registry.get_toolset_metadata.return_value = {
            "display_name": "Jira App",
            "description": "Issue tracker",
            "icon_path": "/icons/jira.png",
            "category": "productivity",
            "tools": [{"name": "search", "description": "Search"}]
        }

        result, _auth = await get_authenticated_toolsets("u1", "o1", config_service, registry)
        assert len(result) == 1
        toolset = result[0]
        assert toolset["instanceId"] == "inst1"
        assert toolset["name"] == "jira"
        assert toolset["instanceName"] == "My Jira"
        assert toolset["toolsetType"] == "jira"
        assert toolset["authType"] == "OAUTH"
        assert toolset["displayName"] == "Jira App"
        assert toolset["description"] == "Issue tracker"
        assert toolset["iconPath"] == "/icons/jira.png"
        assert toolset["category"] == "productivity"
        assert toolset["toolCount"] == 1
        assert toolset["isAuthenticated"] is True
        assert toolset["createdAtTimestamp"] == 1234567890
        assert toolset["updatedAtTimestamp"] == 1234567900


    @pytest.mark.asyncio
    async def test_treats_none_authtype_as_authenticated_without_credentials(self) -> None:
        """NONE-auth toolsets must be available to agents without stored credentials."""
        from app.api.routes.toolsets import get_authenticated_toolsets

        config_service = AsyncMock()
        instances = [
            {
                "_id": "inst_none",
                "orgId": "o1",
                "toolsetType": "calculator",
                "instanceName": "Calculator",
                "authType": "NONE",
            },
            {
                "_id": "inst_token_unauthed",
                "orgId": "o1",
                "toolsetType": "jira",
                "instanceName": "Jira",
                "authType": "API_TOKEN",
            },
        ]

        async def mock_get_config(path, default=None, **_kwargs):
            """Return instances while simulating no stored user credentials."""
            if "toolset-instances" in path:
                return instances
            return None

        config_service.get_config = mock_get_config
        registry = MagicMock()
        registry.get_toolset_metadata.return_value = {
            "display_name": "Calculator",
            "description": "Performs math operations",
            "tools": [{"name": "add", "description": "Add two numbers"}],
        }

        result, auth_by_instance = await get_authenticated_toolsets("u1", "o1", config_service, registry)

        assert len(result) == 1
        assert result[0]["instanceId"] == "inst_none"
        assert result[0]["authType"] == "NONE"
        assert result[0]["isAuthenticated"] is True
        assert auth_by_instance["inst_none"] == {
            "isAuthenticated": True,
            "authType": "NONE",
        }
        assert "inst_token_unauthed" not in auth_by_instance

    @pytest.mark.asyncio
    async def test_none_authtype_ignores_stale_unauthenticated_record(self) -> None:
        """NONE-auth toolsets must synthesize authenticated state even if stale auth is false."""
        from app.api.routes.toolsets import get_authenticated_toolsets

        config_service = AsyncMock()
        instances = [
            {
                "_id": "inst_none",
                "orgId": "o1",
                "toolsetType": "calculator",
                "instanceName": "Calculator",
                "authType": "NONE",
            }
        ]

        async def mock_get_config(path, default=None, **_kwargs):
            """Return a stale unauthenticated record for the NONE-auth instance."""
            if "toolset-instances" in path:
                return instances
            if "inst_none" in path:
                return {"isAuthenticated": False, "authType": "NONE", "scope": "personal"}
            return None

        config_service.get_config = mock_get_config
        registry = MagicMock()
        registry.get_toolset_metadata.return_value = {
            "display_name": "Calculator",
            "tools": [],
        }

        result, auth_by_instance = await get_authenticated_toolsets("u1", "o1", config_service, registry)

        assert len(result) == 1
        assert result[0]["instanceId"] == "inst_none"
        assert auth_by_instance["inst_none"] == {
            "isAuthenticated": True,
            "authType": "NONE",
            "scope": "personal",
        }

    @pytest.mark.asyncio
    async def test_missing_empty_or_none_authtype_without_credentials_fails_closed(self) -> None:
        """Missing or empty authType must not be interpreted as NONE."""
        from app.api.routes.toolsets import get_authenticated_toolsets

        config_service = AsyncMock()
        instances = [
            {"_id": "inst_missing", "orgId": "o1", "toolsetType": "custom"},
            {"_id": "inst_empty", "orgId": "o1", "toolsetType": "custom", "authType": ""},
            {"_id": "inst_none_value", "orgId": "o1", "toolsetType": "custom", "authType": None},
        ]

        async def mock_get_config(path, default=None, **_kwargs):
            """Return malformed auth-type instances without credential records."""
            if "toolset-instances" in path:
                return instances
            return None

        config_service.get_config = mock_get_config
        registry = MagicMock()
        registry.get_toolset_metadata.return_value = {"tools": []}

        result, auth_by_instance = await get_authenticated_toolsets("u1", "o1", config_service, registry)

        assert result == []
        assert auth_by_instance == {}



class TestIsActionsEnabled:
    """No env override exists — resolution is `config_service` (via the shared
    `read_platform_feature_flag` helper) -> `FeatureFlagService` fallback ->
    default True. Every "no signal" path must resolve to `True`, since
    Actions/toolsets are pre-existing functionality rather than an opt-in
    feature."""

    @pytest.mark.asyncio
    async def test_reads_platform_settings_flag_true(self) -> None:
        from app.api.routes.toolsets import is_actions_enabled

        cfg = MagicMock()
        cfg.get_config = AsyncMock(
            return_value={"featureFlags": {"ENABLE_ACTIONS": True}}
        )
        bridge_cas(cfg)
        assert await is_actions_enabled(cfg) is True

    @pytest.mark.asyncio
    async def test_reads_platform_settings_flag_false(self) -> None:
        from app.api.routes.toolsets import is_actions_enabled

        cfg = MagicMock()
        cfg.get_config = AsyncMock(
            return_value={"featureFlags": {"ENABLE_ACTIONS": False}}
        )
        bridge_cas(cfg)
        assert await is_actions_enabled(cfg) is False

    @pytest.mark.asyncio
    async def test_platform_settings_flag_absent_defaults_true(self) -> None:
        from app.api.routes.toolsets import is_actions_enabled

        cfg = MagicMock()
        cfg.get_config = AsyncMock(return_value={"featureFlags": {}})
        bridge_cas(cfg)
        assert await is_actions_enabled(cfg) is True

    @pytest.mark.asyncio
    async def test_platform_settings_read_failure_answers_the_safe_value(self) -> None:
        """A store that cannot be read never switches Actions back on over an admin's opt-out."""
        from app.api.routes.toolsets import is_actions_enabled

        cfg = MagicMock()
        cfg.get_config = AsyncMock(side_effect=RuntimeError("etcd down"))
        bridge_cas(cfg)
        assert await is_actions_enabled(cfg) is False

    @pytest.mark.asyncio
    async def test_falls_back_to_feature_flag_service(self) -> None:
        from app.api.routes.toolsets import is_actions_enabled

        mock_ffs = MagicMock()
        mock_ffs.is_feature_enabled.return_value = False
        with patch(
            "app.services.featureflag.featureflag.FeatureFlagService.get_service",
            return_value=mock_ffs,
        ):
            assert await is_actions_enabled(None) is False

    @pytest.mark.asyncio
    async def test_feature_flag_service_unavailable_defaults_true(self) -> None:
        from app.api.routes.toolsets import is_actions_enabled

        with patch(
            "app.services.featureflag.featureflag.FeatureFlagService.get_service",
            side_effect=RuntimeError("unwired"),
        ):
            assert await is_actions_enabled(None) is True


@pytest.fixture(autouse=True)
def _bound_org() -> Iterator[str]:
    """The auth middleware binds the verified token's org; these tests call the route functions directly."""
    yield from bind_test_org("o1")
