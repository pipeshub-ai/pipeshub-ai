"""Tests for update_connector_instance_auth_config (lines 2700-3018).

Covers deep OAuth paths including:
- Admin + OAUTH with/without credentials
- OAuth config creation, update, fallback
- Non-OAUTH auth types (field filtering)
- OAuth metadata with redirect URI
- Connector scope fallback
- Cleanup of existing connector instances
- Error paths (update returns None, general exception)
"""

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.config.constants.arangodb import CollectionNames
from app.config.constants.http_status_code import HttpStatusCode
from app.config.redaction import REDACTED_PLACEHOLDER
from app.connectors.api.router import (
    _ensure_connector_initialized,
    _OAuthAppSave,
    _require_auth_is_object,
    update_connector_instance_auth_config,
)
from app.utils.user_messages import not_found
from tests.support.config_double import bridge_cas
from tests.unit.connectors.services.local_run_stub import end_local_run, local_run

_ROUTER = "app.connectors.api.router"


@pytest.fixture(autouse=True)
def _edition_resolvers():
    """Stand-ins for the two edition-bound lookups, so these tests run the same in either edition.

    A save that names an OAuth app must find it, and the config service is the container's;
    these tests are about the rest of the save.
    """

    async def _resolve(container, config_path, org_id, config_id, config_service):
        return {"_id": config_id, "orgId": org_id}

    with (
        patch(f"{_ROUTER}.resolve_oauth_config", side_effect=_resolve),
        patch(f"{_ROUTER}.resolve_config_service", side_effect=lambda container, org_id: container.config_service()),
    ):
        yield


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_container(config_service, *, connectors_map=None):
    """Build a mock container with a real logger and the given config_service."""
    container = MagicMock()
    container.logger = MagicMock(return_value=logging.getLogger("test"))
    container.config_service = MagicMock(return_value=config_service)
    if connectors_map is not None:
        container.connectors_map = connectors_map
    return container


def _make_request(
    *,
    user: dict | None = None,
    headers: dict | None = None,
    body: dict | None = None,
    container: Any | None = None,
    connector_registry: Any | None = None,
    is_admin: bool = False,
):
    """Build a minimal mock FastAPI Request."""
    req = MagicMock()

    _headers = headers or {}
    user_data = dict(user or {"userId": "u1", "orgId": "o1"})
    if "role" not in user_data:
        user_data["role"] = "admin" if is_admin else "member"
    req.state = MagicMock()
    req.state.user = MagicMock()
    req.state.user.get = lambda k, default=None: user_data.get(k, default)

    req.headers = MagicMock()
    req.headers.get = lambda k, default=None: _headers.get(k, default)

    req.json = AsyncMock(return_value=body if body is not None else {})

    _container = container or MagicMock()
    req.app = MagicMock()
    req.app.container = _container
    req.app.state = MagicMock()
    req.app.state.connector_registry = connector_registry or AsyncMock()

    return req


def _make_config_service(
    instance_config: dict | None = None,
    oauth_configs: list | None = None,
    endpoints: dict | None = None,
):
    """Build an AsyncMock config_service whose get_config returns real dicts.

    The function under test calls ``existing_config.copy()`` and
    ``existing_oauth_configs`` as a list, so we must return genuine
    Python objects — never bare AsyncMock instances.
    """
    _instance_config = instance_config or {
        "auth": {"connectorScope": "personal"},
        "credentials": None,
    }
    _oauth_configs = oauth_configs if oauth_configs is not None else []
    _endpoints = endpoints or {
        "frontend": {"publicEndpoint": "https://app.example.com"},
    }

    async def _get_config(path, **kwargs):
        if "/services/connectors/" in path and path.endswith("/config"):
            return _instance_config
        if "/services/oauth/" in path:
            return _oauth_configs
        if path == "/services/endpoints":
            return _endpoints
        return kwargs.get("default", {})

    svc = AsyncMock()
    svc.get_config = AsyncMock(side_effect=_get_config)
    svc.set_config = AsyncMock(return_value=True)
    bridge_cas(svc)
    return svc


def _make_connector_registry(*, update_return=None):
    """Build an AsyncMock connector registry."""
    reg = AsyncMock()
    reg.get_connector_metadata = AsyncMock(return_value={
        "config": {
            "auth": {
                "schemas": {
                    "OAUTH": {"redirectUri": "oauth/callback"},
                },
                "oauthConfigs": {
                    "OAUTH": {
                        "authorizeUrl": "https://auth.example.com/authorize",
                        "tokenUrl": "https://auth.example.com/token",
                        "scopes": ["read", "write"],
                    },
                },
            },
        },
    })
    reg.update_connector_instance = AsyncMock(
        return_value=update_return if update_return is not None else {"_key": "conn1"}
    )
    return reg


def _base_instance(**overrides):
    """Return a default instance dict for get_validated_connector_instance."""
    inst = {
        "_key": "conn1",
        "type": "GOOGLE_DRIVE",
        "name": "Google Drive Connector",
        "isActive": False,
        "authType": "OAUTH",
        "scope": "personal",
        "createdBy": "u1",
    }
    inst.update(overrides)
    return inst


# Common patch targets
_PATCH_VALIDATE = f"{_ROUTER}.get_validated_connector_instance"
_PATCH_OAUTH_FIELDS = f"{_ROUTER}._get_oauth_field_names_from_registry"
_PATCH_SECRET_OAUTH_FIELDS = f"{_ROUTER}._get_secret_oauth_field_names_from_registry"
_PATCH_NAME_CONFLICT = f"{_ROUTER}._check_oauth_name_conflict"
_PATCH_CREATE_OAUTH = f"{_ROUTER}._create_or_update_oauth_config"
_PATCH_OAUTH_PATH = f"{_ROUTER}._get_oauth_config_path"
_PATCH_TIMESTAMP = f"{_ROUTER}.get_epoch_timestamp_in_ms"


def _standard_patches(
    instance=None,
    oauth_fields=None,
    create_oauth_return="oauth-123",
):
    """Return a dict of common patch kwargs for stacking decorators."""
    return {
        "instance": instance or _base_instance(),
        "oauth_fields": oauth_fields or ["clientId", "clientSecret"],
        "create_oauth_return": create_oauth_return,
    }


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestAdminOAuthCreatesNewConfig:
    """1. Admin + OAUTH + has credentials + no existing oauth_app_id
       -> creates new OAuth config."""

    async def test_creates_new_oauth_config(self):
        config_service = _make_config_service()
        registry = _make_connector_registry()
        container = _make_container(config_service)

        body = {
            "auth": {"clientId": "cid", "clientSecret": "csec"},
            "baseUrl": "https://app.example.com",
        }
        request = _make_request(
            is_admin=True,
            body=body,
            container=container,
            connector_registry=registry,
        )
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value={"scope": "personal"})

        with (
            patch(f"{_ROUTER}.forget_workspace_name", new_callable=AsyncMock) as forget,
            patch(_PATCH_VALIDATE, new_callable=AsyncMock, return_value=_base_instance()),
            patch(_PATCH_OAUTH_FIELDS, return_value=["clientId", "clientSecret"]),
            patch(_PATCH_SECRET_OAUTH_FIELDS, return_value={"clientSecret"}),
            patch(_PATCH_NAME_CONFLICT) as mock_conflict,
            patch(_PATCH_CREATE_OAUTH, new_callable=AsyncMock, return_value="oauth-new-1"),
            patch(_PATCH_OAUTH_PATH, return_value="/services/oauth/googledrive"),
            patch(_PATCH_TIMESTAMP, return_value=1234567890),
        ):
            result = await update_connector_instance_auth_config(
                "conn1", request, graph_provider
            )

        # The next sign-in may choose another workspace.
        forget.assert_awaited_once_with(config_service, "conn1")
        assert result["success"] is True
        assert result["config"]["auth"]["oauthConfigId"] == "oauth-new-1"
        # Credentials are cleared in the store and never sent back
        saved = config_service.set_config.await_args.args[1]
        assert saved["credentials"] is None
        assert saved["oauth"] is None
        assert "credentials" not in result["config"]
        assert "oauth" not in result["config"]
        # Only secret OAuth fields are filtered for OAUTH type — clientSecret
        # lives only in the shared OAuth-app config. clientId is not secret
        # (it leaks in the authorize URL anyway) and stays on the instance
        # config alongside other non-secret OAuth fields like instanceUrl.
        assert "clientSecret" not in result["config"]["auth"]
        assert result["config"]["auth"]["clientId"] == "cid"
        # Name conflict was checked (no oauth_app_id means new config)
        mock_conflict.assert_called_once()


class TestAdminOAuthUpdatesExistingConfigFound:
    """2. Admin + OAUTH + has credentials + has oauth_app_id + config found
       -> updates existing OAuth config."""

    async def test_updates_existing_oauth_config(self):
        existing_oauth_cfgs = [
            {
                "_id": "oauth-existing",
                "orgId": "o1",
                "oauthInstanceName": "My Drive",
                "clientId": "old-cid",
            },
        ]
        config_service = _make_config_service(oauth_configs=existing_oauth_cfgs)
        registry = _make_connector_registry()
        container = _make_container(config_service)

        body = {
            "auth": {
                "clientId": "new-cid",
                "clientSecret": "new-csec",
                "oauthConfigId": "oauth-existing",
            },
            "baseUrl": "https://app.example.com",
        }
        request = _make_request(
            is_admin=True,
            body=body,
            container=container,
            connector_registry=registry,
        )
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value={"scope": "personal"})

        with (
            # A team connector: an admin changes an org app only there.
            patch(_PATCH_VALIDATE, new_callable=AsyncMock, return_value=_base_instance(scope="team")),
            patch(_PATCH_OAUTH_FIELDS, return_value=["clientId", "clientSecret"]),
            patch(_PATCH_NAME_CONFLICT) as mock_conflict,
            patch(
                _PATCH_CREATE_OAUTH,
                new_callable=AsyncMock,
                return_value="oauth-existing",
            ) as mock_create,
            patch(_PATCH_OAUTH_PATH, return_value="/services/oauth/googledrive"),
            patch(_PATCH_TIMESTAMP, return_value=1234567890),
        ):
            result = await update_connector_instance_auth_config(
                "conn1", request, graph_provider
            )

        assert result["success"] is True
        assert result["config"]["auth"]["oauthConfigId"] == "oauth-existing"
        # _create_or_update_oauth_config called with the existing oauth_app_id
        mock_create.assert_called_once()
        call_kwargs = mock_create.call_args
        assert call_kwargs.kwargs.get("oauth_app_id") == "oauth-existing"
        # No name conflict check when name is unchanged (existing name kept)
        mock_conflict.assert_not_called()


class TestAdminOAuthUpdatesExistingConfigNotFound:
    """3. Admin + OAUTH + has credentials + has oauth_app_id + config NOT found
       -> a new OAuth config is created and the connector is linked to it."""

    async def test_config_not_found_creates_a_new_one_and_keeps_the_connectors_auth(self):
        # oauth_app_id won't match anything in existing configs
        existing_oauth_cfgs = [
            {"_id": "other-id", "orgId": "o1", "oauthInstanceName": "Other"},
        ]
        config_service = _make_config_service(
            instance_config={"auth": {"connectorScope": "personal", "includeJiraScope": True}, "credentials": None},
            oauth_configs=existing_oauth_cfgs,
        )
        registry = _make_connector_registry()
        container = _make_container(config_service)

        body = {
            "auth": {
                "clientId": "cid",
                "clientSecret": "csec",
                "oauthConfigId": "nonexistent-id",
            },
            "baseUrl": "https://app.example.com",
        }
        request = _make_request(
            is_admin=True,
            body=body,
            container=container,
            connector_registry=registry,
        )
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value={"scope": "personal"})

        with (
            patch(_PATCH_VALIDATE, new_callable=AsyncMock, return_value=_base_instance()),
            patch(_PATCH_OAUTH_FIELDS, return_value=["clientId", "clientSecret"]),
            patch(_PATCH_NAME_CONFLICT),
            patch(_PATCH_SECRET_OAUTH_FIELDS, return_value={"clientSecret"}),
            patch(
                _PATCH_CREATE_OAUTH,
                new_callable=AsyncMock,
                return_value="oauth-brand-new",
            ) as create_oauth,
            patch(_PATCH_OAUTH_PATH, return_value="/services/oauth/googledrive"),
            patch(_PATCH_TIMESTAMP, return_value=1234567890),
        ):
            result = await update_connector_instance_auth_config(
                "conn1", request, graph_provider
            )

        assert create_oauth.await_args.kwargs["oauth_app_id"] is None
        auth = result["config"]["auth"]
        assert auth["oauthConfigId"] == "oauth-brand-new"
        # The app lookup must not replace the connector's own stored auth.
        assert auth["includeJiraScope"] is True
        assert auth["connectorScope"] == "personal"


class TestAdminOAuthNoCredentialsHasAppId:
    """4. Admin + OAUTH + no credentials + has oauth_app_id
       -> uses existing config without creating/updating."""

    async def test_uses_existing_without_creating(self):
        config_service = _make_config_service()
        registry = _make_connector_registry()
        container = _make_container(config_service)

        body = {
            "auth": {"oauthConfigId": "oauth-preset"},
            "baseUrl": "https://app.example.com",
        }
        request = _make_request(
            is_admin=True,
            body=body,
            container=container,
            connector_registry=registry,
        )
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value={"scope": "personal"})

        with (
            patch(_PATCH_VALIDATE, new_callable=AsyncMock, return_value=_base_instance()),
            patch(_PATCH_OAUTH_FIELDS, return_value=["clientId", "clientSecret"]),
            patch(_PATCH_NAME_CONFLICT) as mock_conflict,
            patch(
                _PATCH_CREATE_OAUTH,
                new_callable=AsyncMock,
            ) as mock_create,
            patch(_PATCH_OAUTH_PATH, return_value="/services/oauth/googledrive"),
            patch(_PATCH_TIMESTAMP, return_value=1234567890),
        ):
            result = await update_connector_instance_auth_config(
                "conn1", request, graph_provider
            )

        assert result["success"] is True
        # Should store the existing oauthConfigId
        assert result["config"]["auth"]["oauthConfigId"] == "oauth-preset"
        # _create_or_update_oauth_config should NOT be called
        mock_create.assert_not_called()
        mock_conflict.assert_not_called()


class TestAdminOAuthNoCredentialsNoAppId:
    """5. Admin + OAUTH + no credentials + no oauth_app_id -> skips OAuth ops."""

    async def test_skips_oauth_operations(self):
        config_service = _make_config_service()
        registry = _make_connector_registry()
        container = _make_container(config_service)

        body = {
            "auth": {"someOtherField": "value"},
            "baseUrl": "https://app.example.com",
        }
        request = _make_request(
            is_admin=True,
            body=body,
            container=container,
            connector_registry=registry,
        )
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value={"scope": "personal"})

        with (
            patch(_PATCH_VALIDATE, new_callable=AsyncMock, return_value=_base_instance()),
            patch(_PATCH_OAUTH_FIELDS, return_value=["clientId", "clientSecret"]),
            patch(
                _PATCH_CREATE_OAUTH,
                new_callable=AsyncMock,
            ) as mock_create,
            patch(_PATCH_OAUTH_PATH, return_value="/services/oauth/googledrive"),
            patch(_PATCH_TIMESTAMP, return_value=1234567890),
        ):
            result = await update_connector_instance_auth_config(
                "conn1", request, graph_provider
            )

        assert result["success"] is True
        # No OAuth config created or updated
        mock_create.assert_not_called()
        # No oauthConfigId should be set since none was provided
        assert "oauthConfigId" not in result["config"]["auth"] or result["config"]["auth"].get("oauthConfigId") is None


class TestNonOAuthAuthType:
    """6. Non-OAUTH auth type -> keeps all fields (no credential filtering)."""

    async def test_keeps_all_fields_for_api_token(self):
        config_service = _make_config_service()
        registry = _make_connector_registry()
        container = _make_container(config_service)

        body = {
            "auth": {"apiToken": "tok-123", "clientId": "keep-me"},
        }
        instance = _base_instance(authType="API_TOKEN")
        request = _make_request(
            is_admin=True,
            body=body,
            container=container,
            connector_registry=registry,
        )
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value={"scope": "personal"})

        with (
            patch(_PATCH_VALIDATE, new_callable=AsyncMock, return_value=instance),
            patch(_PATCH_TIMESTAMP, return_value=1234567890),
        ):
            result = await update_connector_instance_auth_config(
                "conn1", request, graph_provider
            )

        assert result["success"] is True
        # For non-OAUTH, all fields should be preserved (no filtering)
        assert result["config"]["auth"]["apiToken"] == "tok-123"
        assert result["config"]["auth"]["clientId"] == "keep-me"


class TestOAuthMetadataRedirectUriWithBaseUrl:
    """7. OAuth metadata with redirect URI + base_url provided."""

    async def test_redirect_uri_uses_provided_base_url(self):
        config_service = _make_config_service(
            endpoints={"frontend": {"publicEndpoint": "https://custom.example.com"}},
        )
        registry = _make_connector_registry()
        container = _make_container(config_service)

        body = {
            "auth": {"oauthConfigId": "oauth-1"},
            "baseUrl": "https://custom.example.com",
        }
        request = _make_request(
            is_admin=True,
            body=body,
            container=container,
            connector_registry=registry,
        )
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value={"scope": "personal"})

        with (
            patch(_PATCH_VALIDATE, new_callable=AsyncMock, return_value=_base_instance()),
            patch(_PATCH_OAUTH_FIELDS, return_value=["clientId", "clientSecret"]),
            patch(_PATCH_TIMESTAMP, return_value=1234567890),
        ):
            result = await update_connector_instance_auth_config(
                "conn1", request, graph_provider
            )

        assert result["success"] is True
        auth = result["config"]["auth"]
        assert auth["redirectUri"] == "https://custom.example.com/oauth/callback"
        assert auth["scopes"] == ["read", "write"]
        assert auth["authorizeUrl"] == "https://auth.example.com/authorize"
        assert auth["tokenUrl"] == "https://auth.example.com/token"

    async def test_redirect_uri_ignores_base_url_not_matching_configured_frontend(self) -> None:
        config_service = _make_config_service()
        registry = _make_connector_registry()
        container = _make_container(config_service)

        body = {
            "auth": {"oauthConfigId": "oauth-1"},
            "baseUrl": "app://.",
        }
        request = _make_request(
            is_admin=True,
            body=body,
            container=container,
            connector_registry=registry,
        )
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value={"scope": "personal"})

        with (
            patch(_PATCH_VALIDATE, new_callable=AsyncMock, return_value=_base_instance()),
            patch(_PATCH_OAUTH_FIELDS, return_value=["clientId", "clientSecret"]),
            patch(_PATCH_TIMESTAMP, return_value=1234567890),
        ):
            result = await update_connector_instance_auth_config(
                "conn1", request, graph_provider
            )

        assert result["success"] is True
        auth = result["config"]["auth"]
        assert auth["redirectUri"] == "https://app.example.com/oauth/callback"
        assert auth["scopes"] == ["read", "write"]
        assert auth["authorizeUrl"] == "https://auth.example.com/authorize"
        assert auth["tokenUrl"] == "https://auth.example.com/token"


class TestOAuthMetadataRedirectUriNoBaseUrl:
    """8. OAuth metadata with redirect URI + no base_url (fetches from endpoints)."""

    async def test_redirect_uri_fetches_from_endpoints(self):
        config_service = _make_config_service(
            endpoints={
                "frontend": {"publicEndpoint": "https://default.example.com"},
            },
        )
        registry = _make_connector_registry()
        container = _make_container(config_service)

        # No baseUrl provided
        body = {
            "auth": {"oauthConfigId": "oauth-1"},
        }
        request = _make_request(
            is_admin=True,
            body=body,
            container=container,
            connector_registry=registry,
        )
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value={"scope": "personal"})

        with (
            patch(_PATCH_VALIDATE, new_callable=AsyncMock, return_value=_base_instance()),
            patch(_PATCH_OAUTH_FIELDS, return_value=["clientId", "clientSecret"]),
            patch(_PATCH_TIMESTAMP, return_value=1234567890),
        ):
            result = await update_connector_instance_auth_config(
                "conn1", request, graph_provider
            )

        assert result["success"] is True
        auth = result["config"]["auth"]
        assert auth["redirectUri"] == "https://default.example.com/oauth/callback"


class TestConnectorScopeMissing:
    """9. The connector instance carries no scope -> fetches it from graph_provider."""

    async def test_fetches_scope_from_graph_when_missing(self):
        # Instance config has no connectorScope
        config_service = _make_config_service(
            instance_config={"auth": {}, "credentials": None},
        )
        registry = _make_connector_registry()
        container = _make_container(config_service)

        body = {
            "auth": {"oauthConfigId": "oauth-1"},
            "baseUrl": "https://app.example.com",
        }
        request = _make_request(
            is_admin=True,
            body=body,
            container=container,
            connector_registry=registry,
        )
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(
            return_value={"scope": "organization"}
        )

        with (
            patch(_PATCH_VALIDATE, new_callable=AsyncMock, return_value=_base_instance(scope=None)),
            patch(_PATCH_OAUTH_FIELDS, return_value=["clientId", "clientSecret"]),
            patch(_PATCH_TIMESTAMP, return_value=1234567890),
        ):
            result = await update_connector_instance_auth_config(
                "conn1", request, graph_provider
            )

        assert result["success"] is True
        assert result["config"]["auth"]["connectorScope"] == "organization"
        assert graph_provider.get_document.call_count == 1
        graph_provider.get_document.assert_called_with(
            "conn1", CollectionNames.APPS.value
        )


class TestCleanupExistingConnector:
    """10. Cleanup existing connector in connectors_map."""

    async def test_cleans_up_existing_connector_instance(self):
        mock_connector = AsyncMock()
        mock_connector.cleanup = AsyncMock()
        connectors_map = {"conn1": mock_connector}

        config_service = _make_config_service()
        registry = _make_connector_registry()
        container = _make_container(config_service, connectors_map=connectors_map)

        body = {
            "auth": {"apiToken": "new-token"},
        }
        instance = _base_instance(authType="API_TOKEN")
        request = _make_request(
            body=body,
            container=container,
            connector_registry=registry,
        )
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value={"scope": "personal"})

        with (
            patch(_PATCH_VALIDATE, new_callable=AsyncMock, return_value=instance),
            patch(_PATCH_TIMESTAMP, return_value=1234567890),
        ):
            result = await update_connector_instance_auth_config(
                "conn1", request, graph_provider
            )

        assert result["success"] is True
        mock_connector.cleanup.assert_called_once()
        # Connector should be removed from the map
        assert "conn1" not in connectors_map


    async def test_a_credential_change_mid_sync_rebuilds_and_closes_the_old_instance_after_the_run(
        self,
    ) -> None:
        """A kept instance would sync on with the old credentials after re-enable."""
        old_connector = AsyncMock()
        connectors_map = {"conn1": old_connector}
        container = _make_container(_make_config_service(), connectors_map=connectors_map)
        request = _make_request(
            body={"auth": {"apiToken": "new-token"}},
            container=container,
            connector_registry=_make_connector_registry(),
        )
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value={"scope": "personal"})
        fresh_connector = MagicMock()

        with local_run() as run, \
             patch(_PATCH_VALIDATE, new_callable=AsyncMock,
                   return_value=_base_instance(authType="API_TOKEN")), \
             patch(_PATCH_TIMESTAMP, return_value=1234567890), \
             patch("app.connectors.api.router._build_and_store_connector",
                   new_callable=AsyncMock, return_value=fresh_connector) as build:
            await update_connector_instance_auth_config("conn1", request, graph_provider)
            enabled = await _ensure_connector_initialized(
                container, "conn1", "Jira", MagicMock(), graph_provider, "u1", "o1",
                is_admin=True, logger=logging.getLogger("test"),
            )

            assert enabled is fresh_connector
            build.assert_awaited_once()
            old_connector.cleanup.assert_not_awaited()
            await end_local_run(run)

        old_connector.cleanup.assert_awaited_once()


class TestCleanupErrorIsLoggedNotRaised:
    """11. Cleanup error is logged, not raised."""

    async def test_cleanup_error_does_not_propagate(self):
        mock_connector = AsyncMock()
        mock_connector.cleanup = AsyncMock(side_effect=RuntimeError("cleanup boom"))
        connectors_map = {"conn1": mock_connector}

        config_service = _make_config_service()
        registry = _make_connector_registry()
        container = _make_container(config_service, connectors_map=connectors_map)

        body = {
            "auth": {"apiToken": "tok"},
        }
        instance = _base_instance(authType="API_TOKEN")
        request = _make_request(
            body=body,
            container=container,
            connector_registry=registry,
        )
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value={"scope": "personal"})

        with (
            patch(_PATCH_VALIDATE, new_callable=AsyncMock, return_value=instance),
            patch(_PATCH_TIMESTAMP, return_value=1234567890),
        ):
            # Should NOT raise despite cleanup failure
            result = await update_connector_instance_auth_config(
                "conn1", request, graph_provider
            )

        assert result["success"] is True
        mock_connector.cleanup.assert_called_once()


class TestUpdateInstanceReturnsNone:
    """12. update_connector_instance returns None -> raises 500."""

    async def test_answers_404_when_update_returns_none(self):
        config_service = _make_config_service()
        registry = _make_connector_registry(update_return=None)
        # Explicitly set update to return None
        registry.update_connector_instance = AsyncMock(return_value=None)
        container = _make_container(config_service)

        body = {
            "auth": {"apiToken": "tok"},
        }
        instance = _base_instance(authType="API_TOKEN", name="My Connector")
        request = _make_request(
            body=body,
            container=container,
            connector_registry=registry,
        )
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value={"scope": "personal"})

        with (
            patch(_PATCH_VALIDATE, new_callable=AsyncMock, return_value=instance),
            patch(_PATCH_TIMESTAMP, return_value=1234567890),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await update_connector_instance_auth_config(
                    "conn1", request, graph_provider
                )

        assert exc_info.value.status_code == HttpStatusCode.NOT_FOUND.value
        assert exc_info.value.detail == not_found("This connector")


class TestGeneralExceptionRaises500:
    """13. General exception -> raises 500."""

    async def test_unexpected_error_raises_500(self):
        config_service = _make_config_service()
        registry = _make_connector_registry()
        container = _make_container(config_service)

        body = {
            "auth": {"apiToken": "tok"},
        }
        request = _make_request(
            body=body,
            container=container,
            connector_registry=registry,
        )
        graph_provider = AsyncMock()

        with (
            patch(
                _PATCH_VALIDATE,
                new_callable=AsyncMock,
                side_effect=ValueError("something broke"),
            ),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await update_connector_instance_auth_config(
                    "conn1", request, graph_provider
                )

        assert exc_info.value.status_code == HttpStatusCode.INTERNAL_SERVER_ERROR.value
        # the person is told what failed and what to do, not the exception text
        assert exc_info.value.detail == "We couldn't save this connector's sign-in details. Please try again; if it keeps failing, contact your admin."
        assert "something broke" not in exc_info.value.detail


class TestOAuthCreateFailsRaises500:
    """_create_or_update_oauth_config returns None -> raises 500."""

    async def test_oauth_create_failure_raises_500(self):
        config_service = _make_config_service()
        registry = _make_connector_registry()
        container = _make_container(config_service)

        body = {
            "auth": {"clientId": "cid", "clientSecret": "csec"},
            "baseUrl": "https://app.example.com",
        }
        request = _make_request(
            is_admin=True,
            body=body,
            container=container,
            connector_registry=registry,
        )
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value={"scope": "personal"})

        with (
            patch(_PATCH_VALIDATE, new_callable=AsyncMock, return_value=_base_instance()),
            patch(_PATCH_OAUTH_FIELDS, return_value=["clientId", "clientSecret"]),
            patch(_PATCH_NAME_CONFLICT),
            patch(
                _PATCH_CREATE_OAUTH,
                new_callable=AsyncMock,
                return_value=None,  # Failure
            ),
            patch(_PATCH_OAUTH_PATH, return_value="/services/oauth/googledrive"),
            patch(_PATCH_TIMESTAMP, return_value=1234567890),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await update_connector_instance_auth_config(
                    "conn1", request, graph_provider
                )

        assert exc_info.value.status_code == HttpStatusCode.INTERNAL_SERVER_ERROR.value
        assert "OAuth" in exc_info.value.detail


class TestAdminOAuthUpdateExistingChangeName:
    """Admin + OAUTH + credentials + oauth_app_id found + new name provided
    that differs from existing -> checks name conflict."""

    async def test_name_change_triggers_conflict_check(self):
        existing_oauth_cfgs = [
            {
                "_id": "oauth-existing",
                "orgId": "o1",
                "oauthInstanceName": "Old Name",
                "clientId": "old-cid",
            },
        ]
        config_service = _make_config_service(oauth_configs=existing_oauth_cfgs)
        registry = _make_connector_registry()
        container = _make_container(config_service)

        body = {
            "auth": {
                "clientId": "new-cid",
                "clientSecret": "new-csec",
                "oauthConfigId": "oauth-existing",
                "oauthInstanceName": "New Name",
            },
            "baseUrl": "https://app.example.com",
        }
        request = _make_request(
            is_admin=True,
            body=body,
            container=container,
            connector_registry=registry,
        )
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value={"scope": "personal"})

        with (
            # A team connector: an admin changes an org app only there.
            patch(_PATCH_VALIDATE, new_callable=AsyncMock, return_value=_base_instance(scope="team")),
            patch(_PATCH_OAUTH_FIELDS, return_value=["clientId", "clientSecret"]),
            patch(_PATCH_NAME_CONFLICT) as mock_conflict,
            patch(
                _PATCH_CREATE_OAUTH,
                new_callable=AsyncMock,
                return_value="oauth-existing",
            ),
            patch(_PATCH_OAUTH_PATH, return_value="/services/oauth/googledrive"),
            patch(_PATCH_TIMESTAMP, return_value=1234567890),
        ):
            result = await update_connector_instance_auth_config(
                "conn1", request, graph_provider
            )

        assert result["success"] is True
        # Name changed from "Old Name" to "New Name" -> conflict check
        mock_conflict.assert_called_once()
        args = mock_conflict.call_args
        assert args[0][1] == "New Name"  # name arg
        assert args[0][2] == "o1"  # org_id
        assert args[1]["exclude_index"] == 0  # exclude_index kwarg


class TestNonAdminOAuthSkipsOAuthOps:
    """Non-admin user with OAUTH type -> skips admin OAuth operations
    but still processes OAuth metadata."""

    async def test_non_admin_skips_admin_oauth_path(self):
        config_service = _make_config_service()
        registry = _make_connector_registry()
        container = _make_container(config_service)

        body = {
            "auth": {"oauthConfigId": "oauth-1"},
            "baseUrl": "https://app.example.com",
        }
        request = _make_request(
            body=body,
            container=container,
            connector_registry=registry,
        )
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value={"scope": "personal"})

        with (
            patch(_PATCH_VALIDATE, new_callable=AsyncMock, return_value=_base_instance()),
            patch(
                _PATCH_CREATE_OAUTH,
                new_callable=AsyncMock,
            ) as mock_create,
            patch(_PATCH_TIMESTAMP, return_value=1234567890),
        ):
            result = await update_connector_instance_auth_config(
                "conn1", request, graph_provider
            )

        assert result["success"] is True
        # Admin OAuth creation path not entered
        mock_create.assert_not_called()
        # OAuth metadata still applied (redirect URI, scopes, etc.)
        auth = result["config"]["auth"]
        assert "redirectUri" in auth
        assert auth["scopes"] == ["read", "write"]


class TestExistingOAuthConfigsNotAList:
    """When get_config for oauth path returns a non-list (e.g., dict), it should
    be normalized to an empty list."""

    async def test_non_list_oauth_configs_normalized(self):
        # Return a dict instead of a list for oauth configs
        async def _get_config(path, **kwargs):
            if "/services/connectors/" in path and path.endswith("/config"):
                return {"auth": {"connectorScope": "personal"}, "credentials": None}
            if "/services/oauth/" in path:
                return {"not": "a list"}  # Not a list!
            if path == "/services/endpoints":
                return {"frontend": {"publicEndpoint": "https://app.example.com"}}
            return kwargs.get("default", {})

        config_service = AsyncMock()
        config_service.get_config = AsyncMock(side_effect=_get_config)
        config_service.set_config = AsyncMock(return_value=True)
        bridge_cas(config_service)

        registry = _make_connector_registry()
        container = _make_container(config_service)

        body = {
            "auth": {"clientId": "cid", "clientSecret": "csec"},
            "baseUrl": "https://app.example.com",
        }
        request = _make_request(
            is_admin=True,
            body=body,
            container=container,
            connector_registry=registry,
        )
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value={"scope": "personal"})

        with (
            patch(_PATCH_VALIDATE, new_callable=AsyncMock, return_value=_base_instance()),
            patch(_PATCH_OAUTH_FIELDS, return_value=["clientId", "clientSecret"]),
            patch(_PATCH_NAME_CONFLICT),
            patch(
                _PATCH_CREATE_OAUTH,
                new_callable=AsyncMock,
                return_value="oauth-new",
            ),
            patch(_PATCH_OAUTH_PATH, return_value="/services/oauth/googledrive"),
            patch(_PATCH_TIMESTAMP, return_value=1234567890),
        ):
            # Should not crash - non-list is handled gracefully
            result = await update_connector_instance_auth_config(
                "conn1", request, graph_provider
            )

        assert result["success"] is True


class TestExistingConfigEmpty:
    """When get_config for instance returns None/falsy, code should default to {}."""

    async def test_empty_existing_config_handled(self):
        async def _get_config(path, **kwargs):
            if "/services/connectors/" in path and path.endswith("/config"):
                return None  # Empty/None config
            if path == "/services/endpoints":
                return {"frontend": {"publicEndpoint": "https://app.example.com"}}
            return kwargs.get("default", {})

        config_service = AsyncMock()
        config_service.get_config = AsyncMock(side_effect=_get_config)
        config_service.set_config = AsyncMock(return_value=True)
        bridge_cas(config_service)

        registry = _make_connector_registry()
        container = _make_container(config_service)

        body = {
            "auth": {"apiToken": "tok"},
            "baseUrl": "https://app.example.com",
        }
        instance = _base_instance(authType="API_TOKEN")
        request = _make_request(
            body=body,
            container=container,
            connector_registry=registry,
        )
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value={"scope": "personal"})

        with (
            patch(_PATCH_VALIDATE, new_callable=AsyncMock, return_value=instance),
            patch(_PATCH_TIMESTAMP, return_value=1234567890),
        ):
            result = await update_connector_instance_auth_config(
                "conn1", request, graph_provider
            )

        assert result["success"] is True
        assert result["config"]["auth"]["apiToken"] == "tok"
        assert result["config"]["auth"]["connectorScope"] == "personal"


class TestOAuthFieldFilteringKeepsMetadataFields:
    """For OAUTH type, metadata fields (oauthConfigId, oauthInstanceName,
    authType, connectorScope) and non-secret OAuth fields (clientId,
    instanceUrl, ...) are preserved on the instance auth config. Only
    fields tagged ``is_secret=True`` (e.g. clientSecret) are stripped.

    Uses a non-admin request to bypass the admin OAuth creation path and
    focus purely on the field filtering logic.
    """

    async def test_only_secret_fields_stripped_others_preserved(self):
        config_service = _make_config_service()
        registry = _make_connector_registry()
        container = _make_container(config_service)

        body = {
            "auth": {
                "clientId": "kept-not-secret",
                "clientSecret": "stripped-secret",
                "instanceUrl": "https://gitlab.mycompany.com",
                "oauthConfigId": "oauth-1",
                "oauthInstanceName": "My App",
                "authType": "OAUTH",
                "connectorScope": "personal",
                "someExtraField": "should-be-kept",
            },
            "baseUrl": "https://app.example.com",
        }
        # Only the filtering is under test: the OAuth app write is stubbed to keep the link.
        request = _make_request(
            body=body,
            container=container,
            connector_registry=registry,
        )
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value={"scope": "personal"})

        linked_app = {"_id": "oauth-1", "orgId": "o1", "config": {"instanceUrl": "https://gitlab.mycompany.com"}}
        with (
            patch(_PATCH_VALIDATE, new_callable=AsyncMock, return_value=_base_instance()),
            patch(_PATCH_OAUTH_FIELDS, return_value=["clientId", "clientSecret", "instanceUrl"]),
            patch(_PATCH_SECRET_OAUTH_FIELDS, return_value={"clientSecret"}),
            patch(_PATCH_TIMESTAMP, return_value=1234567890),
            patch(f"{_ROUTER}.resolve_oauth_config", AsyncMock(return_value=linked_app)),
            patch(f"{_ROUTER}._handle_oauth_config_creation", AsyncMock(return_value=_OAuthAppSave("oauth-1", written=True))),
        ):
            result = await update_connector_instance_auth_config(
                "conn1", request, graph_provider
            )

        assert result["success"] is True
        auth = result["config"]["auth"]
        # Only secret OAuth fields are stripped.
        assert "clientSecret" not in auth
        # Non-secret OAuth fields stay — runtime needs them on the instance
        # config (e.g. instanceUrl for self-managed GitLab EE / ServiceNow).
        assert auth["clientId"] == "kept-not-secret"
        assert auth["instanceUrl"] == "https://gitlab.mycompany.com"
        # Metadata fields preserved
        assert auth["oauthConfigId"] == "oauth-1"
        assert auth["oauthInstanceName"] == "My App"
        assert auth["connectorScope"] == "personal"
        # Extra non-oauth fields preserved
        assert auth["someExtraField"] == "should-be-kept"


class TestMergePreservesExistingAuthFields:
    """Merging should preserve existing auth fields not in the update body."""

    async def test_existing_fields_preserved_on_merge(self):
        config_service = _make_config_service(
            instance_config={
                "auth": {
                    "connectorScope": "personal",
                    "existingField": "should-survive",
                },
                "credentials": {"old": "cred"},
            },
        )
        registry = _make_connector_registry()
        container = _make_container(config_service)

        body = {
            "auth": {"apiToken": "new-tok"},
        }
        instance = _base_instance(authType="API_TOKEN")
        request = _make_request(
            body=body,
            container=container,
            connector_registry=registry,
        )
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value={"scope": "personal"})

        with (
            patch(_PATCH_VALIDATE, new_callable=AsyncMock, return_value=instance),
            patch(_PATCH_TIMESTAMP, return_value=1234567890),
        ):
            result = await update_connector_instance_auth_config(
                "conn1", request, graph_provider
            )

        assert result["success"] is True
        auth = result["config"]["auth"]
        assert auth["existingField"] == "should-survive"
        assert auth["apiToken"] == "new-tok"
        assert auth["connectorScope"] == "personal"
        # credentials and oauth are cleared in the store and never sent back
        saved = config_service.set_config.await_args.args[1]
        assert saved["credentials"] is None
        assert saved["oauth"] is None
        assert "credentials" not in result["config"]
        assert "oauth" not in result["config"]


class TestConnectorAuthValidation:
    """The connector checks the settings a save would store, before anything is stored."""

    SMB_AUTH = {"server": "fs01.example", "port": "445", "username": "svc", "share": "departments"}

    async def _save(self, body_auth: dict, stored_auth: dict) -> tuple[Any, AsyncMock]:
        config_service = _make_config_service(instance_config={"auth": stored_auth, "credentials": None})
        self.config_service = config_service
        registry = _make_connector_registry()
        registry.get_connector_metadata = AsyncMock(
            return_value={
                "config": {
                    "auth": {
                        "schemas": {"BASIC_AUTH": {"fields": [{"name": "password", "fieldType": "PASSWORD"}]}}
                    }
                }
            }
        )
        request = _make_request(
            is_admin=True,
            body={"auth": body_auth},
            container=_make_container(config_service),
            connector_registry=registry,
        )
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value={"scope": "team"})
        instance = _base_instance(type="SMB", authType="BASIC_AUTH", scope="team")
        with (
            patch(_PATCH_VALIDATE, new_callable=AsyncMock, return_value=instance),
            patch(_PATCH_TIMESTAMP, return_value=1),
        ):
            result = await update_connector_instance_auth_config("conn1", request, graph_provider)
        return result, registry

    async def test_a_required_secret_neither_sent_nor_stored_is_a_400(self) -> None:
        with pytest.raises(HTTPException) as exc_info:
            await self._save(self.SMB_AUTH, {"connectorScope": "team"})

        assert exc_info.value.status_code == HttpStatusCode.BAD_REQUEST.value
        assert exc_info.value.detail == "Password is required."

    async def test_a_stored_secret_counts(self) -> None:
        result, registry = await self._save(self.SMB_AUTH, {**self.SMB_AUTH, "connectorScope": "team", "password": "kept"})

        assert result["config"]["auth"]["password"] == REDACTED_PLACEHOLDER
        assert self.config_service.set_config.await_args.args[1]["auth"]["password"] == "kept"
        registry.update_connector_instance.assert_awaited_once()

    @pytest.mark.parametrize("auth", [None, "secret", ["a"]])
    async def test_auth_that_is_not_an_object_is_a_400(self, auth: object) -> None:
        with pytest.raises(HTTPException) as exc_info:
            await self._save(auth, {"connectorScope": "team"})  # type: ignore[arg-type]

        assert exc_info.value.status_code == HttpStatusCode.BAD_REQUEST.value
        assert exc_info.value.detail == "Auth configuration must be an object."

    @pytest.mark.parametrize("auth", ["secret", ["a"], 5])
    def test_create_refuses_auth_that_is_not_an_object(self, auth: object) -> None:
        with pytest.raises(HTTPException) as exc_info:
            _require_auth_is_object(auth)

        assert exc_info.value.status_code == HttpStatusCode.BAD_REQUEST.value

    def test_a_null_auth_is_fine_only_where_allowed(self) -> None:
        _require_auth_is_object(None, allow_null=True)
        with pytest.raises(HTTPException):
            _require_auth_is_object(None)

    @pytest.mark.parametrize(
        ("change", "detail"),
        [
            ({"server": ""}, "Server is required."),
            ({"port": "99999"}, "Port must be a whole number from 1 to 65535."),
            ({"server": "192.0.2.1\\evil"}, "Server must be a hostname or an IP address"),
            ({"share": "qa/../other"}, "Share must be a single share name"),
        ],
    )
    async def test_bad_fields_are_a_400_and_nothing_is_saved(self, change: dict, detail: str) -> None:
        with pytest.raises(HTTPException) as exc_info:
            await self._save({**self.SMB_AUTH, "password": "p", **change}, {"connectorScope": "team"})

        assert exc_info.value.status_code == HttpStatusCode.BAD_REQUEST.value
        assert exc_info.value.detail.startswith(detail)
