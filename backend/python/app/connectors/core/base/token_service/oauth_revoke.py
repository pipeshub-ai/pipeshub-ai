"""Revoke a connector's OAuth grant at the vendor when the connector is deleted or a user disconnects.

Best-effort: a failure is logged and counted, and never blocks the delete. The token is never logged.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from app import platform_events
from app.connectors.core.base.token_service.oauth_service import OAuthProvider
from app.connectors.core.base.user_access import METHOD_OAUTH
from app.services.janitor.switches import VENDOR_REVOKE, load_switches
from app.utils.oauth_config import (
    carry_oauth_url_settings,
    get_oauth_config,
    pin_oauth_urls,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from logging import Logger

    from app.config.configuration_service import ConfigurationService
    from app.connectors.core.base.user_access import UserConnection

CONNECTORS_DIRECTORY = "/services/connectors/"
# The OAuth apps toolsets sign in with, per toolset type, and the personal toolsets that carry their own client.
TOOLSET_OAUTH_APPS_DIRECTORY = "/services/oauths/toolsets/"
PERSONAL_TOOLSETS_DIRECTORY = "/services/toolset-user-instances/"


def _config_key(connector_id: str) -> str:
    return f"{CONNECTORS_DIRECTORY}{connector_id}/config"


def _client_id(fields: object) -> str | None:
    if not isinstance(fields, dict):
        return None
    value = fields.get("clientId") or fields.get("client_id")
    return str(value) if value else None


def _app_client_ids(apps: object) -> dict[str, str]:
    """OAuth app id -> client id, from a stored list of OAuth apps (``[{_id, config: {clientId}}]``)."""
    out: dict[str, str] = {}
    for app in apps if isinstance(apps, list) else ():
        client = _client_id(app.get("config")) if isinstance(app, dict) else None
        if client:
            out[str(app.get("_id"))] = client
    return out


class _ClientIndex:
    """Resolves the OAuth client id a connector signs in with, following its OAuth app. One per revoke run, so
    each type's app list is read once."""

    def __init__(self, config_service: ConfigurationService) -> None:
        self._config_service = config_service
        self._apps: dict[str, dict[str, str]] = {}

    async def client_of(self, auth: dict[str, Any]) -> str | None:
        app_id = auth.get("oauthConfigId")
        connector_type = str(auth.get("connectorType") or "")
        if app_id and connector_type:
            path = f"/services/oauth/{connector_type.lower().replace(' ', '')}"
            if path not in self._apps:
                self._apps[path] = _app_client_ids(await self._config_service.get_config(path, raise_on_error=True))
            if self._apps[path].get(str(app_id)):
                return self._apps[path][str(app_id)]
        return _client_id(auth)


async def _grant_shared(config_service: ConfigurationService, connector_id: str, auth: dict[str, Any]) -> bool:
    """Whether anything else may hold a grant on the same OAuth client: another connector of any type, or a
    toolset, whether through an OAuth app or a client id of its own.

    A vendor revokes the whole grant for a client and user, across products and scopes, so the other one would
    lose its sign-in if it is the same account; which account each one holds is not stored, so any use of the
    client counts. Raises when something cannot be read: the caller then skips the revoke.
    """
    index = _ClientIndex(config_service)
    client = await index.client_of(auth)
    if client is None:
        return True
    own_key = _config_key(connector_id)
    for key in await config_service.list_keys_in_directory(CONNECTORS_DIRECTORY):
        # Keys may come back with a store prefix in front; the connector's own key is matched by its end.
        if not key.endswith("/config") or key.endswith(own_key):
            continue
        other = await config_service.get_config(key, raise_on_error=True)
        other_auth = other.get("auth") if isinstance(other, dict) else None
        if isinstance(other_auth, dict) and await index.client_of(other_auth) == client:
            return True
    for key in await config_service.list_keys_in_directory(TOOLSET_OAUTH_APPS_DIRECTORY):
        if client in _app_client_ids(await config_service.get_config(key, raise_on_error=True)).values():
            return True
    for key in await config_service.list_keys_in_directory(PERSONAL_TOOLSETS_DIRECTORY):
        instance = await config_service.get_config(key, raise_on_error=True)
        if isinstance(instance, dict) and _client_id(instance.get("auth")) == client:
            return True
    return False


def _revocation_url(connector_type: str, token_url: str) -> str | None:
    from app.connectors.core.registry.oauth_config_registry import (
        get_oauth_config_registry,
    )

    registered = get_oauth_config_registry().get_config(connector_type)
    url = getattr(registered, "revocation_url", None)
    if not url:
        return None
    if url.startswith("/"):
        parts = urlsplit(token_url)
        return f"{parts.scheme}://{parts.netloc}{url}" if parts.scheme and parts.netloc else None
    return url


async def _provider(config_service: ConfigurationService, connector_id: str, connector_type: str, auth: dict[str, Any]) -> OAuthProvider | None:
    # The refresh's own config building, so revoke signs in to the vendor exactly as a refresh does.
    from app.connectors.core.base.token_service.token_refresh_service import (
        TokenRefreshService,
    )

    flow = await TokenRefreshService(config_service, None)._build_complete_oauth_config(connector_id, connector_type, auth)
    carry_oauth_url_settings(connector_type, auth, flow)
    pin_oauth_urls(connector_type, flow)
    oauth_config = get_oauth_config(flow)
    oauth_config.revocation_url = _revocation_url(connector_type, oauth_config.token_url)
    if not oauth_config.revocation_url:
        return None
    return OAuthProvider(config=oauth_config, configuration_service=config_service, credentials_path=_config_key(connector_id))


async def _revoke(
    config_service: ConfigurationService, connector_id: str, logger: Logger, auth: dict[str, Any],
    tokens: list[tuple[object, str]],
) -> str:
    """Revoke with the first token present; returns the outcome."""
    if not (await load_switches(config_service, VENDOR_REVOKE, logger)).get("enabled"):
        return "skipped_disabled"
    token, hint = next(((t, h) for t, h in tokens if isinstance(t, str) and t), ("", ""))
    if not token:
        return "no_token"
    provider = await _provider(config_service, connector_id, str(auth["connectorType"]), auth)
    if provider is None:
        return "no_endpoint"
    try:
        if await _grant_shared(config_service, connector_id, auth):
            return "skipped_shared"
        return "revoked" if await provider.revoke_at_vendor(token, hint) else "failed"
    except Exception:
        # The connectors could not be listed, so whether the grant is shared is unknown.
        return "skipped_shared"
    finally:
        await provider.close()


async def _revoke_logged(
    config_service: ConfigurationService, connector_id: str, logger: Logger,
    tokens_of: Callable[[dict[str, Any]], list[tuple[object, str]]],
) -> None:
    provider_name = "unknown"
    try:
        config = await config_service.get_config(_config_key(connector_id), raise_on_error=True)
        auth = config.get("auth") if isinstance(config, dict) else None
        if not isinstance(auth, dict) or not auth.get("connectorType"):
            return
        provider_name = str(auth["connectorType"])
        outcome = await _revoke(config_service, connector_id, logger, auth, tokens_of(config))
    except Exception as exc:
        logger.warning("vendor_revoke connector=%s failed: %s", connector_id, type(exc).__name__)
        outcome = "failed"
    logger.info("vendor_revoke connector=%s outcome=%s", connector_id, outcome)
    platform_events.emit("connector.vendor_grant.revoked", provider=provider_name, outcome=outcome)


def _connector_tokens(config: dict[str, Any]) -> list[tuple[object, str]]:
    credentials = config.get("credentials")
    credentials = credentials if isinstance(credentials, dict) else {}
    return [(credentials.get("refresh_token"), "refresh_token"), (credentials.get("access_token"), "access_token")]


async def revoke_connector_grant(config_service: ConfigurationService, connector_id: str, logger: Logger) -> None:
    """Revoke the connector's own grant (refresh token first, else the access token). Never raises."""
    await _revoke_logged(config_service, connector_id, logger, _connector_tokens)


async def revoke_user_connection_grant(
    config_service: ConfigurationService, connector_id: str, connection: UserConnection | None, logger: Logger,
) -> None:
    """Revoke one user's own sign-in on a per-user connector. A pasted token is the user's to revoke, not ours,
    and a user who signed in through the connector holds no grant of their own. Never raises."""
    if connection is None or connection.method != METHOD_OAUTH:
        return
    await _revoke_logged(
        config_service, connector_id, logger,
        lambda _config: [(connection.refresh_token, "refresh_token"), (connection.token, "access_token")],
    )
