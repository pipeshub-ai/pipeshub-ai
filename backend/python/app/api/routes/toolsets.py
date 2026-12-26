"""
Toolsets API Routes
Handles toolset registry, OAuth, configuration management, and tool retrieval.

Architecture:
  - Admin creates "toolset instances" (visible org-wide): POST /instances
  - OAuth config for each toolset type stored at /services/oauths/toolsets/{type}
  - Users authenticate against instances: POST /instances/{id}/authenticate (or OAuth)
  - User credentials stored at /services/toolsets/{userId}/{instanceId}
  - GET /my-toolsets returns merged view (instances + user auth status)
  - GET /agents/{agentKey} returns merged view of instances + agent-level auth status
"""

import asyncio
import base64
import copy
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Optional
from urllib.parse import parse_qs, urlencode, urlparse

from dependency_injector.wiring import Provide, inject
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

from app.agents import agent_tool_confirmation
from app.agents import toolset_store
from app.agents.agent_loop import tool_approvals
from app.agents.actions.github import repository_picker
from app.agents.agent_loop.tool_approvals import agent_credentials_admin_only
from app.agents.mcp.tool_kind import toolset_tool_kind
from app.agents.registry.toolset_registry import ToolsetRegistry
from app.agents.capability_sync import sync_capabilities
from app.api.middlewares.auth import (
    require_interactive_session,
    require_interactive_session_except,
    require_scopes,
)
from app.api.middlewares.request_log import (
    add_request_log_fields,
    bind_request_log_fields,
    mark_request_failure,
    path_log_fields,
)
from app.api.request_body import json_object, text_field
from app.config.configuration_service import (
    ConfigKeyNotDeletedError,
    NO_CHANGE,
    ConfigConflict,
    ConfigStoreUnavailable,
    ConfigurationService,
)
from app.config.constants.http_status_code import HttpStatusCode
from app.config.constants.service import OAuthScopes
from app.config.redaction import OAUTH_CLIENT_SECRET_FIELDS
from app.config.replace_unreadable import read_for_save, without_flag
from app.core.org_context import current_org_id, org_of
from app.connectors.core.base.token_service.oauth_service import (
    OAuthConfig,
    OAuthProvider,
    read_oauth_app_list,
    read_oauth_config,
)
from app.connectors.core.constants import AuthFieldKeys
from app.connectors.core.registry.auth_builder import OAuthScopeType
from app.connectors.sources.atlassian.core.auth_fields import (
    apply_confluence_jira_scope,
    apply_confluence_upload_scope,
)
from app.harness.credentials.legacy_records import legacy_records
from app.edition_config import (
    REDACTED_PLACEHOLDER,
    can_reveal_secrets,
    check_user_is_admin,
    get_oauth_credentials_for_toolset,
    get_toolset_by_id,
    hide_secrets_by_default,
    is_redacted_placeholder,
    mask_oauth_secrets,
    resolve_inherited_from_org_id,
)
from app.edition_config import (
    load_instances_for_mutation as edition_load_instances_for_mutation,
)
from app.edition_containers import ConnectorAppContainer
from app.harness.tool_identity.settings import instance_tool_ids_enabled
from app.services.featureflag.config.config import CONFIG
from app.services.featureflag.platform_settings import (
    is_actions_enabled,
    read_platform_feature_flag,
)
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.services.notification.types import (
    NotificationOrigin,
    NotificationSeverity,
    NotificationType,
)
from app.utils.desktop_state import mark_desktop_state, strip_desktop_state
from app.utils.encryption.encryption_service import SecretUnavailable
from app.utils.oauth_config import (
    CREDENTIAL_REENTRY_MESSAGE,
    address_moved,
    apply_tenant_to_microsoft_oauth_url as _apply_tenant_to_microsoft_oauth_url,
)
from app.utils.oauth_config import (
    check_salesforce_login_url_setting,
    extract_oauth_error_message,
    get_oauth_config,
    is_destination_field,
    reuses_secret_for_new_destination,
    schema_field_defaults,
    validate_oauth_destinations,
)
from app.utils import error_class
from app.utils.credential_refresh_log import token_endpoint_error_class
from app.utils.logging_fields import log_event
from app.utils.oauth_errors import authorization_error_class, authorization_error_code
from app.utils.oauth_redirect import resolve_oauth_base_url
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from app.utils.url_fetcher import FetchError, check_http_url_without_resolving, private_addresses_blocked
from app.utils.user_lookup import (
    await_or_503,
    check_agent_permission_or_503,
    get_agent_or_503,
    get_user_or_503,
    raise_if_unavailable,
)
from app.utils.user_messages import action_failed, not_found

# Re-export for client builders / token refresh .
__all__ = [
    "get_oauth_credentials_for_toolset",
    "get_toolset_by_id",
    "router",
]

logger = logging.getLogger(__name__)


@inject
async def _require_actions_enabled(
    config_service: ConfigurationService = Depends(Provide[ConnectorAppContainer.config_service]),
) -> None:
    """Every toolset route answers 403 while the ``ENABLE_ACTIONS`` platform flag is off, and 503 when the settings
    cannot be read or reached, as the MCP and API toolset routes do. Agents read toolsets in process, not here."""
    if not await is_actions_enabled(config_service, on_unreadable="raise"):
        raise HTTPException(status_code=HttpStatusCode.FORBIDDEN.value, detail="Actions are disabled for this organization.")


router = APIRouter(
    prefix="/api/v1/toolsets", tags=["toolsets"],
    dependencies=[
        Depends(_require_actions_enabled), Depends(path_log_fields(instance_id="toolset_id", agent_key="agent_id")),
    ],
)

# What a token may send when it creates or renames a toolset instance. Everything else the
# handlers read (``authConfig``, ``baseUrl``, ``oauthConfigId``, ``oauthInstanceName``, top-level
# ``clientId``/``clientSecret``, and any key added later) holds a credential, creates or links an
# OAuth app, or names the host credentials are sent to, so it takes an interactive session.
# Allowed keys, and why each is safe:
#   instanceName: a label.
#   toolsetType, authType: which toolset and which sign-in form; credentials are elsewhere.
#   scope: whose instance it is (the handler checks the caller may use it).
_TOOLSET_INSTANCE_CREATE_ALLOWED: dict[str, Any] = {
    "instanceName": True, "toolsetType": True, "authType": True, "scope": True,
}
_TOOLSET_INSTANCE_UPDATE_ALLOWED: dict[str, Any] = {"instanceName": True}

# Constants
MAX_AGENT_NAMES_DISPLAY = 3
SPLIT_PATH_EXPECTED_PARTS = 2
ENCRYPTED_KEY_PARTS_COUNT = 2

# OAuth Infrastructure Fields (not credentials)
OAUTH_INFRASTRUCTURE_FIELDS = frozenset({
    "type", "redirectUri", "redirect_uri", "scopes", "authorizeUrl",
    "authorize_url", "tokenUrl", "token_url", "additionalParams",
    "additional_params", "tokenAccessType", "token_access_type",
    "scopeParameterName", "scope_parameter_name", "tokenResponsePath",
    "token_response_path"
})

# Default values
DEFAULT_TOOLSET_INSTANCES_PATH = "/services/toolset-instances"

# ============================================================================
# Toolset OAuth Credentials Helper (for Client Builders)
# ============================================================================
#
# ARCHITECTURE NOTE:
# ------------------
# OAuth client credentials (clientId, clientSecret) are stored centrally in
# OAuth configs at /services/oauths/toolsets/{toolsetType} to enable:
#   1. Single source of truth for credentials across all users
#   2. Admin can update credentials once, affecting all users
#   3. Secure storage - users never see or store these credentials
#
# User-specific auth data stored at /services/toolsets/{instanceId}/{userId}:
#   - credentials: { access_token, refresh_token, expires_in }
#   - isAuthenticated: bool
#   - instanceId: UUID of the toolset instance
#   - oauthConfigId: Reference to the central OAuth config
#
# ============================================================================

# ============================================================================
# Custom Exceptions
# ============================================================================

class ToolsetError(HTTPException):
    """Base exception for toolset operations"""
    def __init__(self, detail: str, status_code: int = 500) -> None:
        super().__init__(status_code=status_code, detail=detail)


class ToolsetNotFoundError(ToolsetError):
    """Toolset not found in registry"""
    def __init__(self, toolset_name: str) -> None:
        # The argument stays for the callers; the detail leaves it out, as it may match nothing.
        super().__init__(
            detail="Toolset not found in registry",
            status_code=HttpStatusCode.NOT_FOUND.value
        )


class ToolsetConfigNotFoundError(ToolsetError):
    """Toolset configuration not found"""
    def __init__(self, toolset_name: str) -> None:
        super().__init__(
            detail=f"Toolset '{toolset_name}' is not configured. Please configure it first.",
            status_code=HttpStatusCode.NOT_FOUND.value
        )


class ToolsetAlreadyExistsError(ToolsetError):
    """Toolset configuration already exists"""
    def __init__(self, toolset_name: str) -> None:
        super().__init__(
            detail=f"Toolset '{toolset_name}' is already configured. Update the existing configuration instead.",
            status_code=HttpStatusCode.CONFLICT.value
        )


class ToolsetInUseError(ToolsetError):
    """Toolset is in use and cannot be deleted"""
    def __init__(self, toolset_name: str, agent_names: list[str]) -> None:
        if len(agent_names) == 1:
            detail = f"Cannot delete toolset '{toolset_name}': currently in use by agent '{agent_names[0]}'. Remove it from the agent first."
        else:
            names_display = ", ".join(f"'{n}'" for n in agent_names[:MAX_AGENT_NAMES_DISPLAY])
            if len(agent_names) > MAX_AGENT_NAMES_DISPLAY:
                names_display += f" and {len(agent_names) - MAX_AGENT_NAMES_DISPLAY} more"
            detail = f"Cannot delete toolset '{toolset_name}': currently in use by {len(agent_names)} agents ({names_display}). Remove it from all agents first."
        super().__init__(detail=detail, status_code=HttpStatusCode.CONFLICT.value)


class InvalidAuthConfigError(ToolsetError):
    """Invalid authentication configuration"""
    def __init__(self, message: str) -> None:
        super().__init__(
            detail=f"Invalid authentication configuration: {message}",
            status_code=HttpStatusCode.BAD_REQUEST.value
        )


class OAuthConfigError(ToolsetError):
    """OAuth configuration error"""
    def __init__(self, message: str) -> None:
        super().__init__(
            detail=f"OAuth configuration error: {message}",
            status_code=HttpStatusCode.BAD_REQUEST.value
        )


# ============================================================================
# Validation Functions
# ============================================================================

def _validate_non_empty_string(value: object, field_name: str) -> str:
    """Validate and return non-empty string, raise error if invalid."""
    if not value or not isinstance(value, str) or not value.strip():
        raise HTTPException(
            status_code=HttpStatusCode.BAD_REQUEST.value,
            detail=f"{field_name} is required and must be a non-empty string"
        )
    return value.strip()


def _validate_list(value: object, field_name: str, *, allow_empty: bool = True) -> list[Any]:
    """Validate and return list, raise error if invalid."""
    if value is None:
        if allow_empty:
            return []
        raise HTTPException(
            status_code=HttpStatusCode.BAD_REQUEST.value,
            detail=f"{field_name} is required"
        )
    if not isinstance(value, list):
        raise HTTPException(
            status_code=HttpStatusCode.BAD_REQUEST.value,
            detail=f"{field_name} must be a list"
        )
    return value


def _validate_dict(value: object, field_name: str, *, allow_empty: bool = True) -> dict[str, Any]:
    """Validate and return dict, raise error if invalid."""
    if value is None:
        if allow_empty:
            return {}
        raise HTTPException(
            status_code=HttpStatusCode.BAD_REQUEST.value,
            detail=f"{field_name} is required"
        )
    if not isinstance(value, dict):
        raise HTTPException(
            status_code=HttpStatusCode.BAD_REQUEST.value,
            detail=f"{field_name} must be an object"
        )
    return value


def _holds_object(value: object) -> bool:
    return isinstance(value, dict) or (isinstance(value, list) and any(_holds_object(v) for v in value))


def _mask_inline_auth(auth: dict[str, Any], secret_fields: frozenset[str]) -> dict[str, Any]:
    """Nested objects (stored tokens) are always hidden whole; declared secrets follow HIDE_SECRET_CONFIG."""
    hide_secrets = hide_secrets_by_default()
    return {
        key: REDACTED_PLACEHOLDER
        if _holds_object(value) or (hide_secrets and key in secret_fields and value)
        else value
        for key, value in mask_oauth_secrets(auth).items()
    }


def _secret_auth_fields(request: Request, instance: dict[str, Any]) -> frozenset[str]:
    """Credential fields the toolset marks secret (or types as a password) for the instance's auth type."""
    try:
        meta = _get_toolset_metadata(_get_registry(request), instance.get("toolsetType", ""))
    except Exception:  # noqa: BLE001 - an unknown toolset still gets its OAuth secret masked
        return OAUTH_CLIENT_SECRET_FIELDS
    declared = {
        field["name"]
        for field in _schema_fields(meta, instance.get("authType"))
        if _declares_secret(field)
    }
    return frozenset(declared) | OAUTH_CLIENT_SECRET_FIELDS


def _schema_fields(meta: dict[str, Any], auth_type: str | None) -> list[dict[str, Any]]:
    """The fields a toolset's metadata declares for an auth type."""
    auth_meta = (meta.get("config") or {}).get("auth") or {}
    schema = (auth_meta.get("schemas") or {}).get((auth_type or "").upper()) or auth_meta.get("schema") or {}
    return [field for field in schema.get("fields", []) if isinstance(field, dict) and field.get("name")]


def _declares_secret(field: dict[str, Any]) -> bool:
    return bool(field.get("isSecret") or field.get("is_secret") or field.get("fieldType") == "PASSWORD")


def _mask_agent_auth(auth: dict[str, Any], meta: dict[str, Any] | None, auth_type: str | None) -> dict[str, Any]:
    """Only fields the schema declares as not secret stay readable; a field it does not declare is masked."""
    readable = {
        field["name"] for field in _schema_fields(meta or {}, auth_type) if not _declares_secret(field)
    } - OAUTH_CLIENT_SECRET_FIELDS
    return {
        key: REDACTED_PLACEHOLDER if value and (key not in readable or _holds_object(value)) else value
        for key, value in auth.items()
    }


def _instance_for_response(
    instance: dict[str, Any],
    *,
    is_admin: bool,
    reveal: bool = False,
    secret_fields: frozenset[str] = OAUTH_CLIENT_SECRET_FIELDS,
) -> dict[str, Any]:
    """Copy of *instance* that is safe to return.

    Its inline ``auth`` holds credentials: non-admins never get it, admins get it
    masked as above unless they asked to see it.
    """
    if "auth" not in instance:
        return instance
    safe = {k: v for k, v in instance.items() if k != "auth"}
    auth = instance["auth"]
    if is_admin and isinstance(auth, dict) and auth:
        safe["auth"] = dict(auth) if reveal else _mask_inline_auth(auth, secret_fields)
    return safe


def _keep_stored_secrets(
    incoming: dict[str, Any],
    stored: dict[str, Any] | None,
    url_fields: frozenset[str] | set[str] = frozenset(),
    defaults: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A client echoing back a masked value must not overwrite the stored secret.

    A stored secret is not carried to a changed address: when ``url_fields`` names an
    address that differs from the stored one, every masked secret must be typed again.
    """
    stored = stored or {}
    merged: dict[str, Any] = {}
    restored = False
    for key, value in incoming.items():
        if not is_redacted_placeholder(value):
            merged[key] = value
        elif key in stored:
            merged[key] = stored[key]
            restored = restored or key not in url_fields
    # An address left out of the save counts as blank, so dropping it cannot carry the secret to a fallback.
    if restored and any(
        not is_redacted_placeholder(incoming.get(key))
        and address_moved(incoming.get(key), stored.get(key), (defaults or {}).get(key))
        for key in url_fields
    ):
        raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail=CREDENTIAL_REENTRY_MESSAGE)
    return merged


def _has_oauth_credentials(auth_config: dict[str, Any]) -> bool:
    """
    Check if auth_config contains actual OAuth credentials (not just infrastructure fields).
    Returns True if ANY credential field has a non-empty value.
    """
    if not auth_config or not isinstance(auth_config, dict):
        return False

    for field, value in auth_config.items():
        # Skip infrastructure fields
        if field in OAUTH_INFRASTRUCTURE_FIELDS:
            continue

        # Check if value is non-empty
        if isinstance(value, str) and value.strip():
            return True
        elif value not in (None, "", [], {}):
            return True

    return False


# ============================================================================
# Helper Functions
# ============================================================================


def _get_user_context(request: Request) -> dict[str, Any]:
    """Extract and validate user context from request"""
    user = getattr(request.state, "user", {})
    user_id = user.get("userId")
    org_id = user.get("orgId")

    if not user_id or not org_id:
        raise HTTPException(
            status_code=HttpStatusCode.UNAUTHORIZED.value,
            detail="Authentication required. Please provide valid user credentials."
        )

    return {"user_id": user_id, "org_id": org_id}


async def _check_user_is_admin(
    user_id: str,
    request: Request,
    config_service: ConfigurationService,
) -> bool:
    """Compat wrapper (old signature) for tests; delegates to edition resolver."""
    org_id = None
    user = getattr(request.state, "user", None) if request is not None else None
    if isinstance(user, dict):
        org_id = user.get("orgId")
    return await check_user_is_admin(user_id, org_id, request, config_service)


async def _load_instances_for_mutation(
    org_id: str,
    config_service: ConfigurationService,
) -> list[dict[str, Any]]:
    """Edition-switched instance list for create/update/delete writes."""
    return await edition_load_instances_for_mutation(org_id, config_service)


async def _save_org_instances(
    org_id: str,
    loaded: list[dict[str, Any]],
    updated: list[dict[str, Any]],
    config_service: ConfigurationService,
) -> None:
    """Write one org's change to the shared instance list, keeping every row the change did not touch.

    The list is one document for every org, and a request holds only its own org's rows, loaded earlier.
    Writing those back as the whole list erased other orgs' instances and any instance a concurrent request
    added (R2 F21). Instead the change (``loaded`` -> ``updated``) is replayed onto the stored list as a
    compare-and-set. An instance deleted since it was loaded is a ``ConfigConflict`` (409), never put back.
    """
    path = _get_instances_path(org_id)
    before = {i.get("_id"): i for i in loaded}
    after = {i.get("_id"): i for i in updated}
    removed = before.keys() - after.keys()
    changed = [i for key, i in after.items() if before.get(key) != i]

    tried: list[list[dict[str, Any]]] = []

    def replay(current: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        rows = [i for i in _validate_list(value=current, field_name="toolset instances")
                if not (org_of(i) == org_id and i.get("_id") in removed)]
        positions = {i.get("_id"): n for n, i in enumerate(rows)}
        for instance in changed:
            at = positions.get(instance.get("_id"))
            if at is not None:
                rows[at] = instance
            elif instance.get("_id") in before:
                raise ConfigConflict(path)
            else:
                rows.append(instance)
        tried.append(rows)
        return rows

    try:
        await config_service.update_config(path, replay, default=[])
    except ConfigStoreUnavailable:
        if not tried:
            raise  # the read failed: nothing was written
        # A write whose answer was lost may still have landed: a fresh read decides (it raises when the store is down).
        stored = await config_service.get_config(path, use_cache=False, keep_in_cache=False, raise_on_error=True)
        if stored != tried[-1]:
            raise


def _get_oauth_config_resolver(request: Request) -> Any | None:
    """Return container oauth_config_resolver if the edition provides one."""
    container = getattr(request.app, "container", None)
    if container is None or not hasattr(container, "oauth_config_resolver"):
        return None
    try:
        return container.oauth_config_resolver()
    except Exception:
        return None


def _get_registry(request: Request) -> ToolsetRegistry:
    """Get and validate toolset registry from app state"""
    registry = getattr(request.app.state, "toolset_registry", None)
    if not registry:
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail="Toolset registry not initialized. Please contact system administrator."
        )
    return registry


def _get_graph_provider(request: Request) -> IGraphDBProvider:
    """
    Get graph provider from app state (same pattern as KB router).
    Graph provider is set at application startup in app.state.graph_provider.
    """
    graph_provider = getattr(request.app.state, 'graph_provider', None)
    if not graph_provider:
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail="Graph provider not initialized. Please contact system administrator."
        )
    return graph_provider


def _get_toolset_metadata(registry: ToolsetRegistry, toolset_type: str) -> dict[str, Any]:
    """Get and validate toolset metadata"""
    if not toolset_type or not toolset_type.strip():
        raise HTTPException(
            status_code=HttpStatusCode.BAD_REQUEST.value,
            detail="Toolset type cannot be empty"
        )

    metadata = registry.get_toolset_metadata(toolset_type)
    if not metadata:
        raise ToolsetNotFoundError(toolset_type)

    if metadata.get("isInternal", False):
        raise ToolsetNotFoundError(toolset_type)

    return metadata


def _tool_kind(tool: dict[str, Any]) -> str:
    """A registry tool's kind (read, write or destructive), as the approval gate sees it."""
    type_tag = next((t.get("value") for t in tool.get("tags") or [] if isinstance(t, dict) and t.get("key") == "type"), None)
    return toolset_tool_kind(tool.get("name", ""), type_tag)


def _declared_schema_fields(request: Request, toolset_type: str, auth_type: str) -> list[dict[str, Any]]:
    """The fields the toolset declares for an auth type."""
    auth_meta = _get_toolset_metadata(_get_registry(request), toolset_type).get("config", {}).get("auth", {})
    schema = (auth_meta.get("schemas") or {}).get((auth_type or "").upper()) or auth_meta.get("schema") or {}
    return [field for field in schema.get("fields", []) if isinstance(field, dict) and field.get("name")]


def _declared_destination_fields(request: Request, toolset_type: str, auth_type: str) -> set[str]:
    """Names of the declared fields that choose which server the credentials are sent to."""
    return {
        field["name"]
        for field in _declared_schema_fields(request, toolset_type, auth_type)
        if is_destination_field(field["name"], field.get("fieldType"))
    }


def _declared_field_defaults(request: Request, toolset_type: str, auth_type: str) -> dict[str, Any]:
    return schema_field_defaults(_declared_schema_fields(request, toolset_type, auth_type))


def _declared_auth_fields(request: Request, instance: dict[str, Any]) -> set[str]:
    """Names of the credential fields the toolset declares for the instance's auth type. A setup field
    (`usage` CONFIGURE, such as the server address) is the instance's, set where the instance is set
    up: a credential save that carries one could move the instance to another server."""
    return {
        field["name"]
        for field in _declared_schema_fields(request, instance.get("toolsetType", ""), instance.get("authType", ""))
        if str(field.get("usage") or "BOTH").upper() != "CONFIGURE"
    }


def _credential_text(value: object) -> str:
    """A credential value as trimmed text; anything that is not a string counts as missing."""
    return value.strip() if isinstance(value, str) else ""


def _refuse_unusable_settings(toolset_type: str, auth_type: str, settings: object) -> None:
    """Refuse settings the toolset's client factory would refuse when an agent builds the client
    (a Jira Cloud site URL that is not an Atlassian site), so the save fails, not the agent run."""
    # Lazy imports: toolsets → factories → clients → toolsets is a circular dependency.
    from app.agents.tools.factories.base import ToolsetMisconfiguredError
    from app.agents.tools.factories.registry import ClientFactoryRegistry

    if not isinstance(settings, dict):
        return
    factory = ClientFactoryRegistry.get_factory((toolset_type or "").lower())
    if factory is None:
        return
    try:
        factory.check_settings(auth_type or "", settings)
    except ToolsetMisconfiguredError as e:
        raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail=str(e)) from e  # user-written message, by the factory


# Other names each database client reads a setting under (`pick_value` in its `build_from_toolset`), per toolset.
_SETTING_ALIASES: dict[str, dict[str, tuple[str, ...]]] = {
    "mariadb": {"host": ("hostname",), "database": ("db", "databaseName")},
    "redshift": {"host": ("hostname", "endpoint"), "database": ("db", "databaseName")},
}
# Left out, the client uses its own default (3306 for MariaDB, 5439 for Redshift), so it is never refused.
_CLIENT_DEFAULTED_SETTINGS = frozenset({"port"})


def _refuse_missing_settings(request: Request, toolset_type: str, auth_type: str, settings: object) -> None:
    """Refuse an instance without a required setting that says which server to use (a Data Center base URL, a
    database host): saved without it, the action exists and can never run. Credentials (usage AUTHENTICATE) are
    each person's to add later, and OAuth apps carry their own settings, so neither is checked here."""
    if (auth_type or "").upper() == "OAUTH" or not isinstance(settings, dict):
        return
    aliases = _SETTING_ALIASES.get((toolset_type or "").lower(), {})
    missing = [
        str(field.get("displayName") or field["name"])
        for field in _declared_schema_fields(request, toolset_type, auth_type)
        if field.get("required") is True
        and str(field.get("usage") or "").upper() == "CONFIGURE"
        and field["name"] not in _CLIENT_DEFAULTED_SETTINGS
        and field.get("defaultValue") in (None, "")
        and not any(
            str(settings.get(key) or "").strip()
            for key in (field["name"], *aliases.get(field["name"], ()))
        )
    ]
    if missing:
        raise HTTPException(
            status_code=HttpStatusCode.BAD_REQUEST.value,
            detail=f"Missing required settings: {', '.join(missing)}.",
        )


def _refuse_unreachable_addresses(request: Request, toolset_type: str, auth_type: str, settings: object) -> None:
    """Refuse a server address that no call may reach: loopback, link-local, cloud metadata, a
    scheme other than http(s), and a private address while PIPESHUB_BLOCK_PRIVATE_ADDRESSES is on.
    The HTTP guard refuses those on every call, so a save that kept one would only fail later, at
    each run, with no reason given. No DNS lookup: a resolver hiccup must not block a save."""
    if not isinstance(settings, dict):
        return
    allow_private = not private_addresses_blocked()
    for field in _declared_schema_fields(request, toolset_type, auth_type):
        name, value = field["name"], settings.get(field["name"])
        if str(field.get("fieldType") or "").upper() != "URL" or not isinstance(value, str) or not value.strip():
            continue
        url = value.strip()
        if not url.lower().startswith(("http://", "https://")):
            if "://" in url:
                raise HTTPException(
                    status_code=HttpStatusCode.BAD_REQUEST.value, detail=f"{name} must be an http or https address.",
                )
            url = f"https://{url}"  # how the client reads an address given without a scheme
        try:
            check_http_url_without_resolving(url, block_non_global=not allow_private, allow_private=allow_private)
        except FetchError as e:
            rule = (
                "must not point to this server (loopback), a link-local or a cloud metadata address"
                if allow_private
                else "must be a public address (PIPESHUB_BLOCK_PRIVATE_ADDRESSES is on)"
            )
            raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail=f"{name} {rule}.") from e
        except ValueError as e:  # urlparse refuses a malformed address, such as an unclosed [IPv6 bracket
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value, detail=f"{name} is not a valid address.",
            ) from e


def _refuse_undeclared_auth_fields(request: Request, instance: dict[str, Any], auth: object) -> None:
    """Refuse credential fields the toolset does not declare, so a save cannot add
    settings (endpoints, client credentials) the instance never asked for.
    """
    if not isinstance(auth, dict):
        raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail="auth must be an object.")
    unexpected = sorted(set(auth) - _declared_auth_fields(request, instance))
    if unexpected:
        raise HTTPException(
            status_code=HttpStatusCode.BAD_REQUEST.value,
            detail=f"Unexpected credential fields for this toolset: {', '.join(unexpected)}",
        )


def _with_omitted_fields_kept(
    request: Request, instance: dict[str, Any], auth: dict[str, Any], stored: object,
) -> dict[str, Any]:
    """`auth` with each stored credential field it leaves out sent as masked, so `_keep_stored_secrets`
    keeps its value: an update that sends only a new token keeps the email it is used with. An
    address left out is not filled in: it counts as blank, so the stored secrets never follow it."""
    if not isinstance(stored, dict):
        return auth
    omitted = {key for key in stored if key not in auth} & _declared_auth_fields(request, instance)
    if omitted:
        omitted -= _declared_destination_fields(request, instance.get("toolsetType", ""), instance.get("authType", ""))
    return {**dict.fromkeys(omitted, REDACTED_PLACEHOLDER), **auth}


async def _instance_for_credential_update(
    instance_id: str, org_id: str, config_service: ConfigurationService, user_id: str | None = None,
) -> dict[str, Any]:
    """The instance a stored credential belongs to (with `user_id`, their own personal instances
    count too). OAuth instances are refused: their tokens come from the OAuth flow, not from a
    saved field."""
    instance = await _find_instance(instance_id, org_id, user_id, config_service)
    if (instance.get("authType") or "").upper() == "OAUTH":
        raise HTTPException(
            status_code=HttpStatusCode.BAD_REQUEST.value,
            detail="OAuth toolsets sign in through the OAuth flow. Use reauthenticate to start a new one.",
        )
    return instance


# ============================================================================
# Storage Path Helpers
# ============================================================================

def _get_instances_path(org_id: str) -> str:
    """
    Etcd path for admin-created toolset instances.
    Single org mode: uses a single global path.

    Args:
        org_id: Organization ID (currently unused in single-org mode)

    Returns:
        str: The etcd path for toolset instances
    """
    return DEFAULT_TOOLSET_INSTANCES_PATH


async def _save_auth_record(
    config_service: ConfigurationService, org_id: str, instance_id: str, owner_id: str, record: dict[str, Any],
    *, user_id: str | None,
) -> None:
    """Saves an owner's credential record, written through the credential bindings (CPD-8)."""
    if not await legacy_records(config_service).save("toolset", org_id, instance_id, owner_id, record, user_id=user_id):
        raise RuntimeError(f"The config store did not save the credentials of toolset instance {instance_id}")


async def _load_toolset_instances(
    org_id: str,
    config_service: ConfigurationService,
) -> list[dict[str, Any]]:
    """
    Load toolset instances from etcd with proper validation and error handling.
    A store that cannot be reached raises (503), never reads as no instances.

    Args:
        org_id: Organization ID
        config_service: Configuration service for etcd access

    Returns:
        List of toolset instance dictionaries

    Raises:
        HTTPException: 503 when the store could not answer (never read as no instances), else 500
    """
    instances_path = _get_instances_path(org_id)
    try:
        instances_data = await config_service.get_config(instances_path, default=[], raise_on_error=True)
        instances = _validate_list(value=instances_data, field_name="toolset instances")
        logger.debug(f"Loaded {len(instances)} toolset instances from {instances_path}")
        return [i for i in instances if i.get("orgId") == org_id]
    except HTTPException:
        raise
    except Exception as e:
        raise_if_unavailable(e)
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail="Failed to access toolset instances. Please try again or contact support."
        ) from e


async def _find_instance(
    instance_id: str, org_id: str, user_id: str | None, config_service: ConfigurationService,
) -> dict[str, Any]:
    """The instance the caller may use: an org instance, or `user_id`'s own personal one (None:
    org instances only, as for a service-account agent). Anyone else's personal instance is a 404,
    administrators included."""
    instances = await _load_toolset_instances(org_id, config_service)
    instance = next((i for i in instances if i.get("_id") == instance_id and i.get("orgId") == org_id), None)
    if instance is None and user_id:
        instance = await await_or_503(toolset_store.get_personal_instance(config_service, org_id, user_id, instance_id))
    if instance is None:
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail=not_found("This toolset"))
    return instance


def _get_user_auth_path(instance_id: str, user_id: str) -> str:
    """
    Etcd path for a user's auth/credentials for a specific toolset instance.
    Keyed by instanceId first so we can list all users of an instance via prefix.
    Path: /services/toolsets/{instanceId}/{userId}
    """
    return f"/services/toolsets/{instance_id}/{user_id}"


def _get_instance_users_prefix(instance_id: str) -> str:
    """
    Etcd prefix to list all user auth records for a given toolset instance.
    Path prefix: /services/toolsets/{instanceId}/
    """
    return f"/services/toolsets/{instance_id}/"


def _get_toolset_oauth_config_path(toolset_type: str) -> str:
    """Etcd path for OAuth config list for a toolset type"""
    return f"/services/oauths/toolsets/{toolset_type.lower()}"


def _generate_instance_id() -> str:
    return str(uuid.uuid4())


def _generate_oauth_config_id() -> str:
    return str(uuid.uuid4())


# ============================================================================
# Auth Config Helpers
# ============================================================================

def _get_oauth_config_from_registry(toolset_type: str, registry: ToolsetRegistry) -> OAuthConfig:
    """Get OAuth config from toolset registry (returns dataclass instance)"""
    metadata = registry.get_toolset_metadata(toolset_type, serialize=False)
    if not metadata:
        raise ToolsetNotFoundError(toolset_type)

    oauth_configs = metadata.get("config", {}).get("_oauth_configs", {})
    oauth_config = oauth_configs.get("OAUTH")

    if not oauth_config:
        raise OAuthConfigError(
            f"Toolset '{toolset_type}' does not support OAuth authentication. "
            f"Supported auth types: {', '.join(metadata.get('supported_auth_types', ['NONE']))}"
        )

    if not hasattr(oauth_config, 'authorize_url') or not hasattr(oauth_config, 'token_url'):
        raise OAuthConfigError(
            f"Toolset '{toolset_type}' has incomplete OAuth configuration"
        )

    return oauth_config


async def _prepare_toolset_auth_config(
    auth_config: dict[str, Any],
    toolset_type: str,
    registry: ToolsetRegistry,
    config_service: ConfigurationService,
    base_url: str | None = None,
    request: Request | None = None
) -> dict[str, Any]:
    """
    Prepare and enrich toolset auth config with OAuth infrastructure fields.
    Only applies to OAUTH auth type.
    """
    auth_type = auth_config.get("type", "").upper()
    if auth_type != "OAUTH":
        return auth_config

    oauth_config = _get_oauth_config_from_registry(toolset_type, registry)
    redirect_path = oauth_config.redirect_uri
    redirect_uri = ""

    if redirect_path:
        oauth_base_url = await resolve_oauth_base_url(config_service, base_url)
        redirect_uri = f"{oauth_base_url}/{redirect_path.lstrip('/')}"

    from app.connectors.core.registry.auth_builder import OAuthScopeType
    scopes = oauth_config.scopes.get_scopes_for_type(OAuthScopeType.AGENT)

    # If a tenantId is supplied in the auth config, substitute it into the
    # Microsoft OAuth URLs so single-tenant Azure AD applications can authenticate.
    tenant_id = auth_config.get("tenantId", "").strip()
    effective_authorize_url = _apply_tenant_to_microsoft_oauth_url(oauth_config.authorize_url, tenant_id)
    effective_token_url = _apply_tenant_to_microsoft_oauth_url(oauth_config.token_url, tenant_id)

    # Enrich auth_config with OAuth infrastructure fields
    # Always update these fields to ensure they're current
    enriched_auth = {
        **auth_config,
        "authorizeUrl": effective_authorize_url,
        "tokenUrl": effective_token_url,
        "redirectUri": redirect_uri,  # Always refreshed based on current base_url
        "scopes": scopes,
    }

    if hasattr(oauth_config, 'additional_params') and oauth_config.additional_params:
        enriched_auth["additionalParams"] = oauth_config.additional_params
    if hasattr(oauth_config, 'token_access_type') and oauth_config.token_access_type:
        enriched_auth["tokenAccessType"] = oauth_config.token_access_type
    if hasattr(oauth_config, 'scope_parameter_name') and oauth_config.scope_parameter_name != "scope":
        enriched_auth["scopeParameterName"] = oauth_config.scope_parameter_name
    if hasattr(oauth_config, 'token_response_path') and oauth_config.token_response_path:
        enriched_auth["tokenResponsePath"] = oauth_config.token_response_path

    return enriched_auth


async def _build_oauth_config(
    auth_config: dict[str, Any],
    toolset_type: str,
    registry: ToolsetRegistry,
    base_url: str | None = None,
    request: Request | None = None
) -> dict[str, Any]:
    """Build OAuth configuration for authorization flow. Callers must pass a validated `base_url`."""
    client_id = auth_config.get("clientId", "").strip()
    client_secret = auth_config.get("clientSecret", "").strip()

    if not client_id or not client_secret:
        raise InvalidAuthConfigError("OAuth Client ID and Client Secret are required")

    oauth_config = _get_oauth_config_from_registry(toolset_type, registry)

    redirect_uri = auth_config.get("redirectUri", "")
    if not redirect_uri:
        redirect_path = oauth_config.redirect_uri
        if base_url:
            redirect_uri = f"{base_url.rstrip('/')}/{redirect_path}"
        else:
            redirect_uri = f"http://localhost:3001/{redirect_path}"

    scopes = auth_config.get("scopes", [])
    if not scopes:
        scopes = oauth_config.scopes.get_scopes_for_type(OAuthScopeType.AGENT)
    scopes = apply_confluence_jira_scope(toolset_type, auth_config, list(scopes))
    scopes = apply_confluence_upload_scope(toolset_type, auth_config, scopes)


    # If a tenantId is supplied in the auth config, substitute it into the
    # Microsoft OAuth URLs so single-tenant Azure AD applications can authenticate.
    tenant_id = auth_config.get("tenantId", "").strip()
    base_authorize_url = auth_config.get("authorizeUrl") or oauth_config.authorize_url
    base_token_url = auth_config.get("tokenUrl") or oauth_config.token_url
    effective_authorize_url = _apply_tenant_to_microsoft_oauth_url(base_authorize_url, tenant_id)
    effective_token_url = _apply_tenant_to_microsoft_oauth_url(base_token_url, tenant_id)

    # Build config - prefer stored values from auth_config
    config = {
        "clientId": client_id,
        "clientSecret": client_secret,
        "redirectUri": redirect_uri,
        "scopes": scopes,
        "authorizeUrl": effective_authorize_url,
        "tokenUrl": effective_token_url,
        "name": toolset_type,
    }

    if "tenantId" in auth_config:
        config["tenantId"] = auth_config["tenantId"]
    if auth_config.get(AuthFieldKeys.LOGIN_URL):
        config[AuthFieldKeys.LOGIN_URL] = auth_config[AuthFieldKeys.LOGIN_URL]

    if "additionalParams" in auth_config:
        config["additionalParams"] = auth_config["additionalParams"]
    elif hasattr(oauth_config, 'additional_params') and oauth_config.additional_params:
        config["additionalParams"] = oauth_config.additional_params

    if "tokenAccessType" in auth_config:
        config["tokenAccessType"] = auth_config["tokenAccessType"]
    elif (
        hasattr(oauth_config, 'token_access_type')
        and oauth_config.token_access_type
        and "access_type" not in config.get("additionalParams", {})
    ):
        config["tokenAccessType"] = oauth_config.token_access_type

    if "scopeParameterName" in auth_config:
        config["scopeParameterName"] = auth_config["scopeParameterName"]
    elif hasattr(oauth_config, 'scope_parameter_name') and oauth_config.scope_parameter_name != "scope":
        config["scopeParameterName"] = oauth_config.scope_parameter_name

    if "tokenResponsePath" in auth_config:
        config["tokenResponsePath"] = auth_config["tokenResponsePath"]
    elif hasattr(oauth_config, 'token_response_path') and oauth_config.token_response_path:
        config["tokenResponsePath"] = oauth_config.token_response_path

    return config


def _format_toolset_data(toolset_name: str, metadata: dict[str, Any], *, include_tools: bool = False) -> dict[str, Any]:
    """Format toolset metadata for API response"""
    tools = metadata.get("tools", [])
    cfg = metadata.get("config", {}) or {}
    data = {
        "name": toolset_name,
        "displayName": metadata.get("display_name", toolset_name),
        "description": metadata.get("description", ""),
        "category": metadata.get("category", "app"),
        "group": metadata.get("group", ""),
        "iconPath": metadata.get("icon_path", ""),
        "supportedAuthTypes": metadata.get("supported_auth_types", []),
        "documentationLinks": cfg.get("documentationLinks", []),
        "toolCount": len(tools)
    }

    if include_tools:
        data["tools"] = [
            {
                "name": tool.get("name", ""),
                "fullName": f"{toolset_name}.{tool.get('name', '')}",
                "displayName": tool.get("name", "").replace("_", " ").title(),
                "description": tool.get("description", ""),
                "parameters": tool.get("parameters", []),
                "returns": tool.get("returns"),
                "tags": tool.get("tags", []),
            }
            for tool in tools
        ]

    return data


def _parse_request_json(data: bytes) -> dict[str, Any]:
    """The body as a JSON object (400 otherwise), without ``replaceUnreadable``: the flag steers the save (see
    app.config.replace_unreadable) and is never part of a stored record."""
    return without_flag(json_object(data))
# ============================================================================
# OAuth Config Management (for toolset types)
# ============================================================================

async def _get_oauth_configs_for_type(
    toolset_type: str,
    config_service: ConfigurationService,
    *,
    for_save: bool = False,
) -> list[dict[str, Any]]:
    """Get the list of OAuth configs stored for a toolset type.

    ``for_save`` is for a route that is about to write the list: under an explicit replacement of an unreadable list
    (``replaceUnreadable``) it answers "none stored", so the new value is built from the request alone.
    """
    path = _get_toolset_oauth_config_path(toolset_type)
    try:
        if for_save:
            configs = await read_for_save(config_service, path, default=[], use_cache=False)
        else:
            # A store that can't be reached is a 503, never "no apps"; one that cannot be decrypted too (SecretUnavailable).
            configs = await await_or_503(read_oauth_app_list(config_service, path))
        return configs if isinstance(configs, list) else []
    except SecretUnavailable:
        raise


def _as_list(value: Any) -> list[dict[str, Any]]:  # noqa: ANN401
    return value if isinstance(value, list) else []


def _replace_by_id(path: str, record_id: str, record: dict[str, Any]) -> Any:  # noqa: ANN401
    """A mutator for ``update_config``: the stored list with the record of this id replaced. A record deleted since it
    was read is a ``ConfigConflict`` (409), never put back."""

    def mutate(current: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        items = _as_list(current)
        if any(i.get("_id") == record_id for i in items):
            return [record if i.get("_id") == record_id else i for i in items]
        raise ConfigConflict(path)

    return mutate


async def _create_or_update_toolset_oauth_config(
    toolset_type: str,
    auth_config: dict[str, Any],
    instance_name: str,
    user_id: str,
    org_id: str,
    config_service: ConfigurationService,
    registry: ToolsetRegistry,
    base_url: str,
    oauth_config_id: str | None = None,
) -> str:
    """
    Create or update an OAuth config for a toolset type.
    Returns the OAuth config _id; a failed save raises HTTPException(500).
    """
    try:
        check_salesforce_login_url_setting(toolset_type, auth_config)
        # The token request sends the client secret to these URLs from the server.
        validate_oauth_destinations(toolset_type, auth_config)
    except ValueError as e:
        raise InvalidAuthConfigError(str(e)) from e

    try:
        oauth_configs = await _get_oauth_configs_for_type(toolset_type, config_service, for_save=True)
        # A copy: the uncached read still leaves the list it returns in the store's cache, and an update
        # refused below (a stored http destination) must not change what later cached reads return.
        oauth_configs = copy.deepcopy(oauth_configs)

        if oauth_config_id:
            # Try to update existing
            for cfg in oauth_configs:
                if cfg.get("_id") == oauth_config_id and cfg.get("orgId") == org_id:
                    if "config" not in cfg:
                        cfg["config"] = {}
                    typed = {k: v for k, v in auth_config.items() if not is_redacted_placeholder(v)}
                    try:
                        registry_urls = _get_oauth_config_from_registry(toolset_type, registry)
                        directory_id = str(typed.get("tenantId") or "").strip()
                        defaults = {
                            "authorizeUrl": _apply_tenant_to_microsoft_oauth_url(registry_urls.authorize_url, directory_id),
                            "tokenUrl": _apply_tenant_to_microsoft_oauth_url(registry_urls.token_url, directory_id),
                        }
                    except Exception:
                        defaults = {}
                    if reuses_secret_for_new_destination(typed, cfg["config"], defaults):
                        raise InvalidAuthConfigError(CREDENTIAL_REENTRY_MESSAGE)
                    # Enrich with infrastructure fields
                    enriched = await _prepare_toolset_auth_config(
                        auth_config, toolset_type, registry, config_service, base_url
                    )
                    # Update all fields dynamically (preserve clientSecret if not provided)
                    for k, v in enriched.items():
                        if k == "type":
                            continue  # Skip type field
                        if is_redacted_placeholder(v):
                            continue  # A masked value echoed back keeps what is stored
                        if k == "clientSecret" and (
                            not v or not str(v).strip() or is_redacted_placeholder(v)
                        ):
                            continue  # Keep existing clientSecret if not provided / redacted
                        cfg["config"][k] = v
                    try:
                        # The app as it is saved: a destination this update kept from the stored app (it did
                        # not send it) receives the client secret too, so an http one is refused, not kept.
                        validate_oauth_destinations(toolset_type, cfg["config"])
                    except ValueError as e:
                        raise InvalidAuthConfigError(str(e)) from e
                    cfg["updatedAtTimestamp"] = get_epoch_timestamp_in_ms()
                    cfg["updatedBy"] = user_id
                    path = _get_toolset_oauth_config_path(toolset_type)
                    await config_service.update_config(path, _replace_by_id(path, oauth_config_id, cfg), default=[])
                    return oauth_config_id
            # Not found - fall through to create
            logger.debug("OAuth config not found, creating new one")

        # Create new OAuth config
        if any(is_redacted_placeholder(v) for v in auth_config.values()):
            raise InvalidAuthConfigError("a masked value cannot be saved. Enter the value again.")
        enriched = await _prepare_toolset_auth_config(
            auth_config, toolset_type, registry, config_service, base_url
        )
        # Store all fields dynamically (except type)
        config_data = {k: v for k, v in enriched.items() if k != "type"}
        # Imported here: edition_config imports this module before it binds this hook.
        from app.edition_config import oauth_create_extra_fields

        now = get_epoch_timestamp_in_ms()
        new_cfg = {
            "_id": _generate_oauth_config_id(),
            "oauthInstanceName": instance_name,
            "toolsetType": toolset_type,
            "userId": user_id,
            "orgId": org_id,
            "config": config_data,
            "createdAtTimestamp": now,
            "updatedAtTimestamp": now,
            "createdBy": user_id,
            "updatedBy": user_id,
            **oauth_create_extra_fields(connector_scope=None, oauth_instance_name=instance_name),
        }
        path = _get_toolset_oauth_config_path(toolset_type)
        await config_service.update_config(path, lambda current: [*_as_list(current), new_cfg], default=[])
        return new_cfg["_id"]

    except (InvalidAuthConfigError, SecretUnavailable, ConfigConflict, ConfigStoreUnavailable):
        raise
    except Exception as e:
        # Saving the instance anyway would leave its client secret inline in the shared instance list.
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail="Failed to save the OAuth app. Please try again.",
        ) from e


async def _get_oauth_config_by_id(
    toolset_type: str,
    oauth_config_id: str,
    org_id: str,
    config_service: ConfigurationService
) -> dict[str, Any] | None:
    """Find an OAuth config by its _id within a toolset type."""
    configs = await _get_oauth_configs_for_type(toolset_type, config_service)
    for cfg in configs:
        if cfg.get("_id") == oauth_config_id and cfg.get("orgId") == org_id:
            return cfg
    return None


async def _resolve_oauth_config_for_flow(
    toolset_type: str,
    oauth_config_id: str,
    org_id: str,
    config_service: ConfigurationService,
    request: Request,
) -> dict[str, Any] | None:
    """Resolve an OAuth config by id, walking the inheritance chain in EE."""
    cfg = await _get_oauth_config_by_id(toolset_type, oauth_config_id, org_id, config_service)
    if cfg:
        return cfg
    resolver = _get_oauth_config_resolver(request)
    if resolver is None:
        return None
    path = _get_toolset_oauth_config_path(toolset_type)
    return await resolver.resolve(path, org_id, oauth_config_id, "toolsets")


def _check_instance_name_conflict(
    instances: list[dict[str, Any]],
    name: str,
    org_id: str,
    toolset_type: str,
    exclude_id: str | None = None
) -> bool:
    """
    Return True if the instance name already exists for the same toolset type in the org.
    Instance names must be unique per toolset type, not globally.
    """
    for inst in instances:
        if inst.get("orgId") != org_id:
            continue
        if inst.get("toolsetType") != toolset_type:
            continue
        if inst.get("instanceName", "").lower() == name.lower():
            if exclude_id and inst.get("_id") == exclude_id:
                continue
            return True
    return False


def _check_oauth_name_conflict(
    oauth_configs: list[dict[str, Any]],
    name: str,
    org_id: str,
    exclude_id: str | None = None
) -> bool:
    """Return True if the OAuth config instance name already exists in the org."""
    for cfg in oauth_configs:
        if cfg.get("orgId") != org_id:
            continue
        if cfg.get("oauthInstanceName", "").lower() == name.lower():
            if exclude_id and cfg.get("_id") == exclude_id:
                continue
            return True
    return False


# ============================================================================
# State Encoding for OAuth Callback
# ============================================================================

def _encode_state_with_instance(
    state: str, instance_id: str, user_id: str, *, is_agent: bool = False
) -> str:
    """Encode OAuth state with instance ID and user/agent ID.

    When ``is_agent=True`` the *user_id* field carries the agentKey and an
    extra ``is_agent`` flag is embedded so the callback can distinguish agent
    OAuth flows from regular user OAuth flows.
    """
    try:
        state_data: dict[str, Any] = {"state": state, "instance_id": instance_id, "user_id": user_id}
        if is_agent:
            state_data["is_agent"] = True
        return base64.urlsafe_b64encode(json.dumps(state_data).encode()).decode()
    except Exception as e:
        raise OAuthConfigError(f"Failed to encode OAuth state: {str(e)}") from e


def _decode_state_with_instance(encoded_state: str) -> dict[str, Any]:
    """Decode OAuth state to extract original state, instance ID, and user/agent ID."""
    try:
        decoded = base64.urlsafe_b64decode(encoded_state.encode()).decode()
        state_data = json.loads(decoded)
        if not (isinstance(state_data, dict) and all(isinstance(state_data.get(k), str) for k in ("state", "instance_id", "user_id"))):
            raise ValueError("Missing required fields in state data")
        return state_data
    except json.JSONDecodeError as e:
        raise OAuthConfigError("Invalid OAuth state format: not valid JSON") from e
    except Exception as e:
        raise OAuthConfigError(f"Failed to decode OAuth state: {str(e)}") from e


# ============================================================================
# Registry Endpoints
# ============================================================================

@router.get("/registry", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ, OAuthScopes.TOOLSET_READ))])
async def get_toolset_registry_endpoint(
    request: Request,
    page: int = Query(1, ge=1, description="Page number"),
    limit: int = Query(20, ge=1, le=200, description="Items per page"),
    search: str | None = Query(None, description="Search term"),
    *,
    include_tools: bool = Query(True, description="Include full tool details"),
    include_tool_count: bool = Query(True, description="Include tool count"),
    group_by_category: bool = Query(True, description="Group by category"),
) -> dict[str, Any]:
    """Get all available toolsets from registry"""
    registry = _get_registry(request)
    all_toolsets = registry.list_toolsets()

    toolsets_by_category = {}
    all_toolsets_list = []

    for toolset_name in all_toolsets:
        metadata = registry.get_toolset_metadata(toolset_name)
        if not metadata or metadata.get("isInternal", False):
            continue

        if search:
            search_lower = search.lower()
            if not any(search_lower in str(metadata.get(field, "")).lower()
                      for field in ["display_name", "description", "group"]):
                continue

        toolset_data = _format_toolset_data(toolset_name=toolset_name, metadata=metadata, include_tools=include_tools)

        if not include_tools and include_tool_count:
            toolset_data["tools"] = []

        all_toolsets_list.append(toolset_data)

        if group_by_category:
            category = toolset_data["category"]
            toolsets_by_category.setdefault(category, []).append(toolset_data)

    total = len(all_toolsets_list)
    start = (page - 1) * limit
    paginated_toolsets = all_toolsets_list[start:start + limit]

    return {
        "status": "success",
        "toolsets": paginated_toolsets if not group_by_category else all_toolsets_list,
        "categorizedToolsets": toolsets_by_category if group_by_category else {},
        "pagination": {
            "page": page,
            "limit": limit,
            "total": total,
            "totalPages": (total + limit - 1) // limit
        }
    }


@router.get("/registry/{toolset_type}/schema", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ, OAuthScopes.TOOLSET_READ))])
async def get_toolset_schema(toolset_type: str, request: Request) -> dict[str, Any]:
    """Get schema/config for a specific toolset"""
    registry = _get_registry(request)
    metadata = _get_toolset_metadata(registry, toolset_type)

    oauth_registry = getattr(request.app.state, "oauth_config_registry", None)
    oauth_config = None
    if oauth_registry and oauth_registry.has_config(toolset_type):
        oauth_config = oauth_registry.get_metadata(toolset_type, source="toolset")

    toolset_config = metadata.get("config", {}) or {}
    return {
        "status": "success",
        "toolset": {
            "name": metadata["name"],
            "displayName": metadata["display_name"],
            "description": metadata["description"],
            "category": metadata["category"],
            "supportedAuthTypes": metadata["supported_auth_types"],
            "documentationLinks": toolset_config.get("documentationLinks", []),
            "config": toolset_config,
            "oauthConfig": oauth_config,
            # Each tool's kind (what it does to data) sets its starting approval rule.
            "tools": [{**tool, "kind": _tool_kind(tool)} for tool in metadata.get("tools", [])],
        }
    }


@router.get("/tools", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ, OAuthScopes.TOOLSET_READ))])
async def get_all_tools(
    request: Request,
    app_name: str | None = Query(None, description="Filter by app/toolset name"),
    tag: str | None = Query(None, description="Filter by tag"),
    search: str | None = Query(None, description="Search in name/description"),
) -> list[dict[str, Any]]:
    """Get all available tools from registry (flat list)"""
    registry = _get_registry(request)
    tools_data = []

    for toolset_name in registry.list_toolsets():
        metadata = registry.get_toolset_metadata(toolset_name)
        if not metadata or metadata.get("isInternal", False):
            continue

        if app_name and toolset_name.lower() != app_name.lower():
            continue

        for tool_def in metadata.get("tools", []):
            tool_name = tool_def.get("name", "")
            tool_tags = tool_def.get("tags", [])

            if tag and tag not in tool_tags:
                continue

            if search:
                search_lower = search.lower()
                if not (search_lower in tool_name.lower() or
                       search_lower in tool_def.get("description", "").lower()):
                    continue

            tools_data.append({
                "app_name": toolset_name.lower(),
                "tool_name": tool_name,
                "full_name": f"{toolset_name.lower()}.{tool_name}",
                "description": tool_def.get("description", ""),
                "parameters": tool_def.get("parameters", []),
                "returns": tool_def.get("returns"),
                "examples": tool_def.get("examples", []),
                "tags": tool_tags,
            })

    return sorted(tools_data, key=lambda x: (x["app_name"], x["tool_name"]))


@router.get("/registry/{toolset_name}/tools", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ, OAuthScopes.TOOLSET_READ))])
async def get_toolset_tools(toolset_name: str, request: Request) -> dict[str, Any]:
    """Get all tools for a specific toolset"""
    registry = _get_registry(request)
    metadata = _get_toolset_metadata(registry, toolset_name)

    tools = [
        {
            "name": tool.get("name", ""),
            "fullName": f"{toolset_name.lower()}.{tool.get('name', '')}",
            "description": tool.get("description", ""),
            "parameters": tool.get("parameters", []),
            "returns": tool.get("returns"),
            "examples": tool.get("examples", []),
            "tags": tool.get("tags", []),
        }
        for tool in metadata.get("tools", [])
    ]

    return {
        "status": "success",
        "toolset": toolset_name,
        "tools": tools,
        "totalCount": len(tools)
    }


# ============================================================================
# Toolset Instance Management (Admin-Created Instances)
# ============================================================================

async def _scope_for_new_instance(
    requested: object, user_context: dict[str, Any], request: Request, config_service: ConfigurationService,
) -> str:
    """Only administrators create org instances; everyone else's are their own. A request for a
    personal instance needs no role. Otherwise an unconfirmed role is an error: reading it as
    "member" would make an administrator's new instance personal, and scope can't change later."""
    if requested not in (None, toolset_store.SCOPE_ORG, toolset_store.SCOPE_PERSONAL):
        raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail="scope must be 'org' or 'personal'.")
    if requested == toolset_store.SCOPE_PERSONAL:
        return toolset_store.SCOPE_PERSONAL
    if await _check_user_is_admin(user_context["user_id"], request, config_service):
        return toolset_store.SCOPE_ORG
    return toolset_store.SCOPE_PERSONAL


def _personal_setting_fields(request: Request, toolset_type: str, auth_type: str) -> set[str]:
    """What a personal instance may store: the fields its toolset asks for at setup (a server
    address, an OAuth app's client ID and secret). Never endpoints, scopes or a redirect, which
    would decide where its sign-ins and tokens go."""
    return {
        field["name"]
        for field in _declared_schema_fields(request, toolset_type, auth_type)
        if str(field.get("usage") or "BOTH").upper() != "AUTHENTICATE"
    }


async def _validated_personal_settings(
    request: Request, toolset_type: str, auth_type: str, settings: dict[str, Any],
) -> dict[str, Any]:
    """A personal instance's settings, refused unless they're its toolset's setup fields, an
    OAuth instance has its own client, and every address is public."""
    allowed = _personal_setting_fields(request, toolset_type, auth_type)
    if toolset_store.connects_by_host(allowed):
        raise HTTPException(
            status_code=HttpStatusCode.BAD_REQUEST.value,
            detail="Only an administrator can add this action: it connects to a server by its host name.",
        )
    unexpected = sorted(set(settings) - allowed)
    if unexpected:
        raise HTTPException(
            status_code=HttpStatusCode.BAD_REQUEST.value,
            detail=f"Unexpected settings for this action: {', '.join(unexpected)}",
        )
    if auth_type == "OAUTH" and not (_credential_text(settings.get("clientId")) and _credential_text(settings.get("clientSecret"))):
        raise HTTPException(
            status_code=HttpStatusCode.BAD_REQUEST.value,
            detail="Enter the client ID and client secret of your own OAuth app.",
        )
    url_fields = {
        field["name"]
        for field in _declared_schema_fields(request, toolset_type, auth_type)
        if str(field.get("fieldType") or "").upper() == "URL"
    }
    try:
        settings = toolset_store.with_url_schemes(settings, url_fields & set(settings))
        await toolset_store.assert_public_addresses(settings)
    except toolset_store.AddressNotAllowedError as e:
        raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail=str(e)) from e  # user-written message
    return settings


async def _create_personal_instance(
    request: Request,
    user_context: dict[str, Any],
    config_service: ConfigurationService,
    *,
    instance_name: str,
    toolset_type: str,
    auth_type: str,
    settings: dict[str, Any],
) -> dict[str, Any]:
    """A user's own instance: only they see it, sign in to it and use it."""
    org_id, user_id = user_context["org_id"], user_context["user_id"]
    settings = await _validated_personal_settings(request, toolset_type, auth_type, settings)
    own = await toolset_store.load_user_instances(config_service, org_id, user_id)
    if len(own) >= toolset_store.max_personal_instances():
        raise HTTPException(
            status_code=HttpStatusCode.CONFLICT.value,
            detail=f"You can have at most {toolset_store.max_personal_instances()} personal actions. Remove one first.",
        )
    if _check_instance_name_conflict(own, instance_name, org_id, toolset_type):
        raise HTTPException(
            status_code=HttpStatusCode.CONFLICT.value,
            detail=f"You already have an action named '{instance_name}' for '{toolset_type}'.",
        )
    now = get_epoch_timestamp_in_ms()
    instance: dict[str, Any] = {
        "_id": _generate_instance_id(),
        "instanceName": instance_name,
        "toolsetType": toolset_type,
        "authType": auth_type,
        "orgId": org_id,
        "createdBy": user_id,
        "scope": toolset_store.SCOPE_PERSONAL,
        "createdAtTimestamp": now,
        "updatedAtTimestamp": now,
        "auth": settings,
    }
    if not await toolset_store.save_personal_instance(config_service, instance):
        raise HTTPException(status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail="Failed to save the action. Please try again.")
    # The control plane installs it as the owner's alone, so their durable runs can use it.
    await sync_capabilities(config_service, org_id)
    return {
        "status": "success",
        "instance": _instance_for_response(instance, is_admin=True, secret_fields=_secret_auth_fields(request, instance)),
        "message": "Toolset instance created successfully.",
    }


@router.post("/instances", dependencies=[Depends(require_interactive_session_except(_TOOLSET_INSTANCE_CREATE_ALLOWED)), Depends(require_scopes(OAuthScopes.CONNECTOR_WRITE, OAuthScopes.TOOLSET_WRITE))])
@inject
async def create_toolset_instance(
    request: Request,
    config_service: ConfigurationService = Depends(Provide[ConnectorAppContainer.config_service])
) -> dict[str, Any]:
    """
    Creates a toolset instance: an org instance for an administrator, a personal one otherwise.
    - Validates the toolset type exists in registry
    - For an org OAUTH instance, creates/links an OAuth config
    - Stores an org instance in /services/toolset-instances (list), a personal one under
      /services/toolset-user-instances/{orgId}/{userId}/{instanceId}
    - Instance name and OAuth config name must be unique within the org (a personal instance's
      name, among its owner's)
    """
    user_context = _get_user_context(request)

    body_data = await request.body()
    body = _parse_request_json(body_data)

    # Validate required fields explicitly
    instance_name = _validate_non_empty_string(body.get("instanceName"), "instanceName")
    toolset_type = _validate_non_empty_string(body.get("toolsetType"), "toolsetType").lower()
    auth_type = _validate_non_empty_string(body.get("authType"), "authType").upper()

    # Optional fields with explicit defaults
    base_url = text_field(body, "baseUrl")
    auth_config = _validate_dict(value=body.get("authConfig"), field_name="authConfig", allow_empty=True)
    oauth_config_id_from_body = text_field(body, "oauthConfigId")
    oauth_instance_name = text_field(body, "oauthInstanceName")

    # Validate toolset type exists
    registry = _get_registry(request)
    metadata = _get_toolset_metadata(registry, toolset_type)

    supported = [a.upper() for a in metadata.get("supported_auth_types", [])]
    if auth_type not in supported and auth_type != "NONE":
        raise HTTPException(
            status_code=HttpStatusCode.BAD_REQUEST.value,
            detail=f"Auth type '{auth_type}' is not supported by toolset '{toolset_type}'. Supported: {supported}"
        )

    _refuse_unusable_settings(toolset_type, auth_type, auth_config)
    _refuse_missing_settings(request, toolset_type, auth_type, auth_config)
    _refuse_unreachable_addresses(request, toolset_type, auth_type, auth_config)

    if await _scope_for_new_instance(body.get("scope"), user_context, request, config_service) == toolset_store.SCOPE_PERSONAL:
        return await _create_personal_instance(
            request, user_context, config_service,
            instance_name=instance_name, toolset_type=toolset_type, auth_type=auth_type, settings=auth_config,
        )

    user_id = user_context["user_id"]
    org_id = user_context["org_id"]

    instances = await _load_instances_for_mutation(org_id, config_service)

    # Check instance name uniqueness within org and toolset type
    if _check_instance_name_conflict(instances, instance_name, org_id, toolset_type):
        raise HTTPException(
            status_code=HttpStatusCode.CONFLICT.value,
            detail=f"A toolset instance named '{instance_name}' already exists for toolset type '{toolset_type}' in this organization."
        )

    # Handle OAuth config creation/selection
    oauth_config_id: str | None = None
    if auth_type == "OAUTH":
        base_url = await resolve_oauth_base_url(config_service, base_url)

        # Case 1: Use existing OAuth config
        if oauth_config_id_from_body:
            existing_config = await _get_oauth_config_by_id(
                toolset_type, oauth_config_id_from_body, org_id, config_service
            )
            if not existing_config:
                inherited_probe = await resolve_inherited_from_org_id(
                    toolset_type=toolset_type,
                    oauth_config_id=oauth_config_id_from_body,
                    org_id=org_id,
                    config_service=config_service,
                    oauth_config_resolver=_get_oauth_config_resolver(request),
                )
                if inherited_probe is None:
                    raise HTTPException(
                        status_code=HttpStatusCode.NOT_FOUND.value,
                        detail=not_found("This sign-in app"),
                    )
            oauth_config_id = oauth_config_id_from_body
            logger.debug(f"Using existing OAuth config for instance {instance_name}")

        # Case 2: Create new OAuth config (if credentials provided)
        else:
            # Determine OAuth instance name (separate from toolset instance name)
            oauth_app_name = oauth_instance_name or instance_name

            # Check OAuth config name uniqueness
            oauth_configs = await _get_oauth_configs_for_type(toolset_type, config_service, for_save=True)
            if _check_oauth_name_conflict(oauth_configs, oauth_app_name, org_id):
                raise HTTPException(
                    status_code=HttpStatusCode.CONFLICT.value,
                    detail=f"An OAuth configuration named '{oauth_app_name}' already exists for toolset '{toolset_type}'."
                )

            # Build auth_config from body fields if provided inline
            if not auth_config:
                auth_config = {
                    "type": "OAUTH",
                    "clientId": body.get("clientId", ""),
                    "clientSecret": body.get("clientSecret", ""),
                }
            else:
                auth_config["type"] = "OAUTH"

            # Check if actual credentials (not just infrastructure fields) are provided
            if _has_oauth_credentials(auth_config):

                oauth_config_id = await _create_or_update_toolset_oauth_config(
                    toolset_type=toolset_type,
                    auth_config=auth_config,
                    instance_name=oauth_app_name,
                    user_id=user_id,
                    org_id=org_id,
                    config_service=config_service,
                    registry=registry,
                    base_url=base_url,
                )
            else:
                logger.debug(
                    f"No OAuth credentials provided for instance '{instance_name}'. "
                    f"Admin must configure OAuth credentials before users can authenticate."
                )

    # Build and save the instance
    now = get_epoch_timestamp_in_ms()
    new_instance: dict[str, Any] = {
        "_id": _generate_instance_id(),
        "instanceName": instance_name,
        "toolsetType": toolset_type,
        "authType": auth_type,
        "orgId": org_id,
        "createdBy": user_id,
        "scope": toolset_store.SCOPE_ORG,
        "createdAtTimestamp": now,
        "updatedAtTimestamp": now,
    }
    if oauth_config_id:
        new_instance["oauthConfigId"] = oauth_config_id
        inherited = await resolve_inherited_from_org_id(
            toolset_type=toolset_type,
            oauth_config_id=oauth_config_id,
            org_id=org_id,
            config_service=config_service,
            oauth_config_resolver=_get_oauth_config_resolver(request),
        )
        if inherited:
            new_instance["inheritedFromOrgId"] = inherited
    elif auth_type != "OAUTH":
        new_instance["auth"] = auth_config
    try:
        await _save_org_instances(org_id, instances, [*instances, new_instance], config_service)
    except (SecretUnavailable, ConfigConflict, ConfigStoreUnavailable):
        raise
    except Exception as e:
        raise_if_unavailable(e)
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail="Failed to save toolset instance. Please try again."
        ) from e

    await sync_capabilities(config_service, org_id)

    return {
        "status": "success",
        "instance": _instance_for_response(
            new_instance, is_admin=True, secret_fields=_secret_auth_fields(request, new_instance)
        ),
        "message": "Toolset instance created successfully."
    }


@router.get("/instances", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ, OAuthScopes.TOOLSET_READ))])
@inject
async def get_toolset_instances(
    request: Request,
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=200),
    search: str | None = Query(None),
    config_service: ConfigurationService = Depends(Provide[ConnectorAppContainer.config_service])
) -> dict[str, Any]:
    """Get all admin-created toolset instances for the organization."""
    user_context = _get_user_context(request)
    org_id = user_context["org_id"]

    instances = await _load_toolset_instances(org_id, config_service)

    # Filter by org (safety)
    instances = [i for i in instances if i.get("orgId") == org_id]

    # Apply search
    if search:
        search_lower = search.lower()
        instances = [
            i for i in instances
            if search_lower in i.get("instanceName", "").lower()
            or search_lower in i.get("toolsetType", "").lower()
        ]

    # Only instances with inline credentials need to know who is asking.
    is_admin = any("auth" in i for i in instances) and await _check_user_is_admin(
        user_context["user_id"], request, config_service
    )

    # Add registry metadata
    registry = _get_registry(request)
    enriched = []
    for inst in instances:
        toolset_type = inst.get("toolsetType", "")
        meta = registry.get_toolset_metadata(toolset_type)
        enriched.append({
            **_instance_for_response(
                inst, is_admin=is_admin, secret_fields=_secret_auth_fields(request, inst)
            ),
            "displayName": meta.get("display_name", toolset_type) if meta else toolset_type,
            "description": meta.get("description", "") if meta else "",
            "iconPath": meta.get("icon_path", "") if meta else "",
            "toolCount": len(meta.get("tools", [])) if meta else 0,
        })

    total = len(enriched)
    start = (page - 1) * limit
    page_items = enriched[start:start + limit]

    return {
        "status": "success",
        "instances": page_items,
        "pagination": {
            "page": page,
            "limit": limit,
            "total": total,
            "totalPages": (total + limit - 1) // limit,
            "hasNext": start + limit < total,
            "hasPrev": page > 1,
        }
    }


@router.get("/instances/{instance_id}", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ, OAuthScopes.TOOLSET_READ))])
@inject
async def get_toolset_instance(
    instance_id: str,
    request: Request,
    config_service: ConfigurationService = Depends(Provide[ConnectorAppContainer.config_service])
) -> dict[str, Any]:
    """
    Get a specific toolset instance: an org one, or the caller's own personal one.
    Admins also receive an org instance's full OAuth config data and authenticatedUserCount;
    an owner gets their personal instance's settings, as an admin gets an org instance's.
    """
    user_context = _get_user_context(request)
    org_id = user_context["org_id"]
    instance = await _find_instance(instance_id, org_id, user_context["user_id"], config_service)
    personal = toolset_store.is_personal(instance)
    is_admin = personal or await _check_user_is_admin(
        user_context["user_id"], request, config_service
    )

    registry = _get_registry(request)
    toolset_type = instance.get("toolsetType", "")
    meta = registry.get_toolset_metadata(toolset_type)

    reveal = is_admin and can_reveal_secrets(request)
    result: dict[str, Any] = {
        **_instance_for_response(
            instance, is_admin=is_admin, reveal=reveal,
            secret_fields=_secret_auth_fields(request, instance),
        ),
        "displayName": meta.get("display_name", toolset_type) if meta else toolset_type,
        "description": meta.get("description", "") if meta else "",
        "iconPath": meta.get("icon_path", "") if meta else "",
        "supportedAuthTypes": meta.get("supported_auth_types", []) if meta else [],
        "toolCount": len(meta.get("tools", [])) if meta else 0,
    }

    # For admins: include OAuth config data (secrets masked per edition) and user count
    if is_admin and not personal and instance.get("authType") == "OAUTH":
        oauth_config_id = instance.get("oauthConfigId")
        if oauth_config_id:
            try:
                oauth_cfg = await _get_oauth_config_by_id(
                    toolset_type, oauth_config_id, org_id, config_service
                )
                is_inherited_oauth = False
                if not oauth_cfg:
                    resolver = _get_oauth_config_resolver(request)
                    if resolver is not None:
                        try:
                            oauth_cfg = await resolver.resolve(
                                _get_toolset_oauth_config_path(toolset_type),
                                org_id,
                                oauth_config_id,
                                "toolsets",
                            )
                            is_inherited_oauth = bool(
                                oauth_cfg and oauth_cfg.get("orgId") != org_id
                            )
                        except Exception:
                            oauth_cfg = None
                elif oauth_cfg.get("orgId") and oauth_cfg.get("orgId") != org_id:
                    is_inherited_oauth = True
                if oauth_cfg:
                    cfg_data = oauth_cfg.get("config", {}) or {}
                    masked = mask_oauth_secrets(
                        cfg_data, is_inherited=is_inherited_oauth, reveal=reveal
                    )
                    oauth_config_dict = {
                        "_id": oauth_cfg.get("_id"),
                        "oauthInstanceName": oauth_cfg.get("oauthInstanceName"),
                        **masked,
                    }
                    if "clientSecret" in cfg_data:
                        oauth_config_dict["clientSecretSet"] = bool(cfg_data["clientSecret"])
                    result["oauthConfig"] = oauth_config_dict
            except Exception as e:
                error_class.log_failure(logger, "toolset.route.failed", e, op="load_oauth_config")

        # Count authenticated users via prefix scan
        try:
            prefix = _get_instance_users_prefix(instance_id)
            user_keys = await config_service.list_keys_in_directory(prefix)
            result["authenticatedUserCount"] = len(user_keys)
        except Exception as e:
            error_class.log_failure(logger, "toolset.route.failed", e, op="count_authenticated_users")
            result["authenticatedUserCount"] = 0

    return {"status": "success", "instance": result}


async def _deauth_all_instance_users(
    instance_id: str,
    config_service: ConfigurationService,
    org_id: str | None = None,
) -> int:
    """
    Deauthenticate all users who have authenticated against the given instance.
    Lists all user auth records under /services/toolsets/{instanceId}/ and
    sets isAuthenticated=False in parallel.

    Returns: number of users deauthenticated.
    """
    prefix = _get_instance_users_prefix(instance_id)
    try:
        user_keys = await config_service.list_keys_in_directory(prefix)
    except Exception as e:
        error_class.log_failure(logger, "toolset.route.failed", e, op="list_user_credentials")
        return 0

    if not user_keys:
        return 0

    now = get_epoch_timestamp_in_ms()

    async def _deauth_one(key: str) -> None:
        def deauth(auth: Any) -> Any:  # noqa: ANN401
            if not auth or not isinstance(auth, dict):
                return NO_CHANGE
            return {**auth, "isAuthenticated": False, "deauthReason": "admin_oauth_config_updated", "deauthAt": now}

        try:
            await legacy_records(config_service).update(
                "toolset", org_id, instance_id, key.rsplit("/", 1)[-1], deauth, narrowing=True
            )
        except Exception as e:
            error_class.log_failure(logger, "toolset.route.failed", e, op="deauth_user")

    await asyncio.gather(*[_deauth_one(k) for k in user_keys])
    return len(user_keys)


async def _update_personal_instance(
    request: Request, instance: dict[str, Any], config_service: ConfigurationService,
) -> dict[str, Any]:
    """The owner renames their personal instance or changes its settings. A new OAuth client
    signs them out of it, as a new org OAuth app does everyone. Its scope never changes."""
    body = _parse_request_json(await request.body())
    loaded = instance
    instance = dict(instance)
    toolset_type, auth_type = instance.get("toolsetType", ""), (instance.get("authType") or "").upper()

    new_name = text_field(body, "instanceName")
    if new_name and new_name.lower() != instance.get("instanceName", "").lower():
        own = await toolset_store.load_user_instances(config_service, instance["orgId"], instance["createdBy"])
        if _check_instance_name_conflict(own, new_name, instance["orgId"], toolset_type, exclude_id=instance["_id"]):
            raise HTTPException(
                status_code=HttpStatusCode.CONFLICT.value,
                detail=f"You already have an action named '{new_name}' for '{toolset_type}'.",
            )
        instance["instanceName"] = new_name

    oauth_client_changed = False
    if "authConfig" in body:
        stored = instance.get("auth") or {}
        incoming = _validate_dict(value=body.get("authConfig"), field_name="authConfig", allow_empty=True)
        settings = await _validated_personal_settings(
            request, toolset_type, auth_type,
            _keep_stored_secrets(incoming, stored, _declared_destination_fields(request, toolset_type, auth_type), _declared_field_defaults(request, toolset_type, auth_type)),
        )
        _refuse_unusable_settings(toolset_type, auth_type, settings)
        oauth_client_changed = auth_type == "OAUTH" and any(
            settings.get(key) != stored.get(key) for key in ("clientId", "clientSecret", "tenantId")
        )
        instance["auth"] = settings

    instance["updatedAtTimestamp"] = get_epoch_timestamp_in_ms()
    if not await toolset_store.save_personal_instance(config_service, instance, replaces=loaded):
        raise HTTPException(status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail="Failed to update the action. Please try again.")
    deauthed = await _deauth_all_instance_users(instance["_id"], config_service, org_of(instance)) if oauth_client_changed else 0
    await sync_capabilities(config_service, org_of(instance))
    return {
        "status": "success",
        "instance": _instance_for_response(instance, is_admin=True, secret_fields=_secret_auth_fields(request, instance)),
        "message": "Toolset instance updated successfully." + (" Sign in to it again with the new OAuth app." if deauthed else ""),
        "deauthenticatedUserCount": deauthed,
    }


@router.put("/instances/{instance_id}", dependencies=[Depends(require_interactive_session_except(_TOOLSET_INSTANCE_UPDATE_ALLOWED)), Depends(require_scopes(OAuthScopes.CONNECTOR_WRITE, OAuthScopes.TOOLSET_WRITE))])
@inject
async def update_toolset_instance(
    instance_id: str,
    request: Request,
    config_service: ConfigurationService = Depends(Provide[ConnectorAppContainer.config_service])
) -> dict[str, Any]:
    """
    Admin updates a toolset instance.
    Supports:
      - Renaming the instance (instanceName)
      - Updating OAuth credentials (authConfig with clientId/clientSecret)
      - Switching to a different existing OAuth config (oauthConfigId)
      - For non-OAuth types (e.g. BASIC_AUTH), replacing instance auth with body authConfig
        (same pattern as create_toolset_instance assigning validated authConfig to instance auth)

    When OAuth credentials are updated, oauthConfigId changes, or the instance is moved
    to another server address, ALL authenticated users for this instance will be
    deauthenticated in parallel so they must re-authenticate: a saved token is never
    sent to a server its owner did not give it to.

    A personal instance is updated by its owner only (`_update_personal_instance`).
    """
    user_context = _get_user_context(request)
    personal = await await_or_503(toolset_store.get_personal_instance(
        config_service, user_context["org_id"], user_context["user_id"], instance_id
    ))
    if personal is not None:
        return await _update_personal_instance(request, personal, config_service)
    is_admin = await _check_user_is_admin(
        user_context["user_id"], request, config_service
    )
    if not is_admin:
        raise HTTPException(status_code=HttpStatusCode.FORBIDDEN.value, detail="Only administrators can update toolset instances.")

    org_id = user_context["org_id"]
    user_id = user_context["user_id"]

    body_data = await request.body()
    body = _parse_request_json(body_data)

    instances = await _load_instances_for_mutation(org_id, config_service)

    idx = next((i for i, inst in enumerate(instances) if inst.get("_id") == instance_id and inst.get("orgId") == org_id), None)
    if idx is None:
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail=not_found("This toolset"))

    loaded = copy.deepcopy(instances)
    instance = instances[idx]
    toolset_type = instance.get("toolsetType", "")
    auth_type = instance.get("authType", "")

    # --- Rename ---
    new_name = text_field(body, "instanceName")
    toolset_type = instance.get("toolsetType", "")
    if new_name and new_name.lower() != instance.get("instanceName", "").lower():
        if _check_instance_name_conflict(instances, new_name, org_id, toolset_type, exclude_id=instance_id):
            raise HTTPException(
                status_code=HttpStatusCode.CONFLICT.value,
                detail=f"A toolset instance named '{new_name}' already exists for toolset type '{toolset_type}'."
            )
        instance["instanceName"] = new_name

    # --- OAuth config switch (link to existing config by ID) ---
    new_oauth_config_id_from_body = text_field(body, "oauthConfigId") if auth_type == "OAUTH" else ""
    oauth_credentials_changed = False
    server_changed = False

    if auth_type == "OAUTH":
        base_url = await resolve_oauth_base_url(config_service, text_field(body, "baseUrl"))

        # Case 1: Admin explicitly sets a different oauthConfigId (switch to existing config)
        if new_oauth_config_id_from_body and new_oauth_config_id_from_body != instance.get("oauthConfigId"):
            existing_cfg = await _get_oauth_config_by_id(
                toolset_type, new_oauth_config_id_from_body, org_id, config_service
            )
            if not existing_cfg:
                resolver = _get_oauth_config_resolver(request)
                inherited_probe = await resolve_inherited_from_org_id(
                    toolset_type=toolset_type,
                    oauth_config_id=new_oauth_config_id_from_body,
                    org_id=org_id,
                    config_service=config_service,
                    oauth_config_resolver=resolver,
                )
                if inherited_probe is None:
                    raise HTTPException(
                        status_code=HttpStatusCode.NOT_FOUND.value,
                        detail=(
                            f"OAuth configuration '{new_oauth_config_id_from_body}' "
                            f"not found for toolset '{toolset_type}'."
                        ),
                    )
            instance["oauthConfigId"] = new_oauth_config_id_from_body
            oauth_credentials_changed = True

        # Case 2: Admin provides new credentials (create or update the linked OAuth config)
        auth_config = _validate_dict(body.get("authConfig"), "authConfig")
        if auth_config:
            registry = _get_registry(request)
            auth_config["type"] = "OAUTH"
            current_oauth_config_id = instance.get("oauthConfigId")

            new_oauth_id = await _create_or_update_toolset_oauth_config(
                toolset_type=toolset_type,
                auth_config=auth_config,
                instance_name=instance.get("instanceName", instance_id),
                user_id=user_id,
                org_id=org_id,
                config_service=config_service,
                registry=registry,
                base_url=base_url,
                oauth_config_id=current_oauth_config_id,
            )
            if new_oauth_id != instance.get("oauthConfigId"):
                instance["oauthConfigId"] = new_oauth_id
            oauth_credentials_changed = True

    elif (auth_type or "").upper() not in ("", "NONE") and "authConfig" in body:
        # Match create_toolset_instance: validated body authConfig is stored on instance["auth"]
        # for non-OAuth types (see create branch `elif auth_type != "OAUTH": new_instance["auth"] = auth_config`).
        auth_config = _validate_dict(
            value=body.get("authConfig"), field_name="authConfig", allow_empty=True
        )
        stored_auth = instance.get("auth") or {}
        address_fields = _declared_destination_fields(request, toolset_type, auth_type)
        defaults = _declared_field_defaults(request, toolset_type, auth_type)
        instance["auth"] = _keep_stored_secrets(auth_config, stored_auth, address_fields, defaults)
        server_changed = any(
            address_moved(instance["auth"].get(key), stored_auth.get(key), defaults.get(key)) for key in address_fields
        )
        _refuse_unusable_settings(toolset_type, auth_type, instance["auth"])
        _refuse_unreachable_addresses(request, toolset_type, auth_type, instance["auth"])

    # Recalculate inheritedFromOrgId server-side when oauth config linkage changed.
    if oauth_credentials_changed and instance.get("oauthConfigId"):
        inherited = await resolve_inherited_from_org_id(
            toolset_type=toolset_type,
            oauth_config_id=instance["oauthConfigId"],
            org_id=org_id,
            config_service=config_service,
            oauth_config_resolver=_get_oauth_config_resolver(request),
        )
        if inherited:
            instance["inheritedFromOrgId"] = inherited
        else:
            instance.pop("inheritedFromOrgId", None)

    instance["updatedAtTimestamp"] = get_epoch_timestamp_in_ms()
    updated = [*instances[:idx], instance, *instances[idx + 1:]]

    try:
        await _save_org_instances(org_id, loaded, updated, config_service)
    except (SecretUnavailable, ConfigConflict, ConfigStoreUnavailable):
        raise
    except Exception as e:
        raise_if_unavailable(e)
        raise HTTPException(status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail="Failed to update toolset instance. Please try again.") from e

    # Deauthenticate all users in parallel if credentials changed, or the server their saved tokens are sent to
    deauthed_count = 0
    if oauth_credentials_changed or server_changed:
        deauthed_count = await _deauth_all_instance_users(instance_id, config_service, org_id)
        if deauthed_count > 0:
            logger.info("Deauthenticated users after an update of the instance", extra={"users": deauthed_count})

    msg = "Toolset instance updated successfully."
    if deauthed_count > 0:
        msg += f" {deauthed_count} user(s) have been deauthenticated and must re-authenticate."

    await sync_capabilities(config_service, org_id)

    return {
        "status": "success",
        "instance": _instance_for_response(
            instance, is_admin=True, secret_fields=_secret_auth_fields(request, instance)
        ),
        "message": msg,
        "deauthenticatedUserCount": deauthed_count,
    }


@router.delete("/instances/{instance_id}", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_DELETE, OAuthScopes.TOOLSET_DELETE))])
@inject
async def delete_toolset_instance(
    instance_id: str,
    request: Request,
    config_service: ConfigurationService = Depends(Provide[ConnectorAppContainer.config_service])
) -> dict[str, Any]:
    """
    Admin deletes an org toolset instance; an owner, their personal one.
    SAFE DELETE: Rejects deletion while any agent uses the instance. Every sign-in to it and its
    tool rules go with it.
    """
    user_context = _get_user_context(request)
    personal = await await_or_503(toolset_store.get_personal_instance(
        config_service, user_context["org_id"], user_context["user_id"], instance_id
    ))
    if personal is not None:
        await _assert_instance_not_in_use(request, personal)
        try:
            deleted_credentials_count = await toolset_store.delete_personal_instance(
                config_service, personal, user_id=user_context["user_id"]
            )
        except Exception as e:
            raise_if_unavailable(e)
            raise HTTPException(status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail="Failed to delete toolset instance. Please try again.") from e
        await sync_capabilities(config_service, current_org_id())
        return {
            "status": "success",
            "message": "Toolset instance deleted successfully.",
            "instanceId": instance_id,
            "deletedCredentialsCount": deleted_credentials_count,
        }
    is_admin = await _check_user_is_admin(
        user_context["user_id"], request, config_service
    )
    if not is_admin:
        raise HTTPException(status_code=HttpStatusCode.FORBIDDEN.value, detail="Only administrators can delete toolset instances.")

    org_id = user_context["org_id"]

    instances = await _load_instances_for_mutation(org_id, config_service)

    instance = next((i for i in instances if i.get("_id") == instance_id and i.get("orgId") == org_id), None)
    if not instance:
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail=not_found("This toolset"))

    await _assert_instance_not_in_use(request, instance)

    updated = [i for i in instances if i.get("_id") != instance_id]

    try:
        # Sign-ins before the list: a delete that can't remove them all keeps the instance listed, so it can be sent again
        deleted_credentials_count = await toolset_store.delete_instance_credentials(
            config_service, instance, user_id=user_context["user_id"]
        )
        await _save_org_instances(org_id, instances, updated, config_service)
        logger.info("Toolset instance deleted successfully.")
    except (SecretUnavailable, ConfigConflict, ConfigStoreUnavailable):
        raise
    except Exception as e:
        raise_if_unavailable(e)
        raise HTTPException(status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail="Failed to delete toolset instance. Please try again.") from e

    await toolset_store.delete_instance_rules(config_service, instance_id)

    message = "Toolset instance deleted successfully."
    if deleted_credentials_count > 0:
        message += f" {deleted_credentials_count} user credential(s) were also deleted."

    await sync_capabilities(config_service, org_id)

    return {
        "status": "success",
        "message": message,
        "instanceId": instance_id,
        "deletedCredentialsCount": deleted_credentials_count
    }


async def _assert_instance_not_in_use(request: Request, instance: dict[str, Any]) -> None:
    """Safe-delete check: block if any agent is using this toolset instance. It must happen BEFORE
    deleting user credentials to prevent data loss, and fails closed when usage can't be checked."""
    instance_id = instance["_id"]
    try:
        graph_provider = _get_graph_provider(request)
        agent_names = await graph_provider.check_toolset_instance_in_use(instance_id)

        # Validate that agent_names is a list (defensive programming)
        if not isinstance(agent_names, list):
            raise HTTPException(
                status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
                detail="Cannot delete toolset instance: Invalid response from agent usage check. Please try again or contact support."
            )

        # Explicit check: if any agents are using this instance, block deletion
        # ToolsetInUseError will automatically be handled by FastAPI (it's an HTTPException)
        if agent_names and len(agent_names) > 0:
            raise ToolsetInUseError(
                toolset_name=instance.get('instanceName', instance_id),
                agent_names=agent_names
            )

    except HTTPException:
        # Let HTTPException (including ToolsetInUseError) propagate - FastAPI handles it automatically
        raise
    except Exception as e:
        # FAIL-CLOSED: Block deletion if we cannot verify (prevent accidental deletion)
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail="Cannot delete toolset instance: Unable to verify if it's in use by agents. Please try again or contact support."
        ) from e


# ============================================================================
# Tool approvals: an instance's rules for its tools (`app/agents/agent_loop/tool_approvals.py`).
# An org instance's are set by an admin for everyone in the organization, and everyone can read
# them; a personal instance's by its owner, the only one who sees them. Kept apart from the
# instance record, which an edit rebuilds.
# ============================================================================

class ToolsetToolRulesBody(BaseModel):
    # Required: a save replaces every rule, so a body that names none by mistake must not clear them. `{}` does.
    tools: dict[str, tool_approvals.Rule]


def _require_tool_rules(instance: dict[str, Any]) -> None:
    # A personal instance's rules are its owner's in every edition; an org instance's need the
    # edition's organization rules.
    if toolset_store.is_personal(instance) or tool_approvals.organization_toolset_tool_rules():
        return
    raise HTTPException(
        status_code=HttpStatusCode.NOT_FOUND.value,
        detail="Organization tool approvals aren't available here. Each person answers the approval card in the chat.",
    )


async def _can_edit_tool_rules(instance: dict[str, Any], user_context: dict[str, Any], request: Request, config_service: ConfigurationService) -> bool:
    # A personal instance found for the caller is theirs: `_find_instance` returns no one else's.
    return toolset_store.is_personal(instance) or await _check_user_is_admin(user_context["user_id"], request, config_service)


@router.get("/instances/{instance_id}/tool-rules", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ, OAuthScopes.TOOLSET_READ))])
@inject
async def get_toolset_tool_rules(
    instance_id: str,
    request: Request,
    config_service: ConfigurationService = Depends(Provide[ConnectorAppContainer.config_service]),
) -> dict[str, Any]:
    """The instance's tool rules; `canEdit` says whether the caller may change them."""
    user_context = _get_user_context(request)
    instance = await _find_instance(instance_id, user_context["org_id"], user_context["user_id"], config_service)
    _require_tool_rules(instance)
    rules = await tool_approvals.load_instance_rules(config_service, instance_id=instance_id)
    can_edit = await _can_edit_tool_rules(instance, user_context, request, config_service)
    return {"tools": rules.tools, "canEdit": can_edit}


@router.put("/instances/{instance_id}/tool-rules", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_WRITE, OAuthScopes.TOOLSET_WRITE))])
@inject
async def update_toolset_tool_rules(
    instance_id: str,
    payload: ToolsetToolRulesBody,
    request: Request,
    config_service: ConfigurationService = Depends(Provide[ConnectorAppContainer.config_service]),
) -> dict[str, Any]:
    """Replaces the instance's tool rules: an org instance's by admins only, as they apply to
    everyone in the organization; a personal instance's by its owner."""
    user_context = _get_user_context(request)
    instance = await _find_instance(instance_id, user_context["org_id"], user_context["user_id"], config_service)
    _require_tool_rules(instance)
    if not await _can_edit_tool_rules(instance, user_context, request, config_service):
        raise HTTPException(status_code=HttpStatusCode.FORBIDDEN.value, detail="Only administrators can change a toolset's tool approvals.")
    metadata = _get_toolset_metadata(_get_registry(request), instance.get("toolsetType", ""))
    unknown = sorted(set(payload.tools) - {tool.get("name") for tool in metadata.get("tools", [])})
    if unknown:
        raise HTTPException(
            status_code=HttpStatusCode.BAD_REQUEST.value,
            detail=f"This toolset has no tool named {', '.join(unknown[:5])}.",
        )
    if not await tool_approvals.save_instance_rules(config_service, tool_approvals.ToolRules(tools=payload.tools), instance_id=instance_id):
        raise HTTPException(status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail="Failed to save the tool approvals.")
    return {"tools": payload.tools, "canEdit": True}


# ============================================================================
# My Toolsets - Merged View (Instances + User Auth Status)
# ============================================================================

@router.get("/my-toolsets", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ, OAuthScopes.TOOLSET_READ, OAuthScopes.CONVERSATION_CHAT, OAuthScopes.AGENT_EXECUTE))])
# Legacy path served by the same handler, so FastAPI resolves its Query defaults (a direct call got Query objects).
@router.get("/configured", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ, OAuthScopes.TOOLSET_READ))])
@inject
async def get_my_toolsets(
    request: Request,
    search: str | None = Query(None),
    page: int = Query(1, ge=1, description="Page number"),
    limit: int = Query(20, ge=1, le=200, description="Items per page"),
    *,
    include_registry: bool = Query(False, alias="includeRegistry"),
    toolset_type: str | None = Query(
        None,
        alias="toolsetType",
        description="When set, only instances for this toolset type (case-insensitive).",
    ),
    auth_status: str | None = Query(
        None,
        alias="authStatus",
        description="Filter by auth status: 'authenticated' or 'not-authenticated'. Omit for all.",
    ),
    scope: str | None = Query(
        None,
        description="'org' leaves the caller's own personal instances out (the admin catalog). Omit for both.",
    ),
    config_service: ConfigurationService = Depends(Provide[ConnectorAppContainer.config_service])
) -> dict[str, Any]:
    """
    Returns all admin-created toolset instances, and the caller's own personal ones, merged
    with the current user's authentication status for each instance.

    Response shape per item:
      instanceId, instanceName, toolsetType, authType, oauthConfigId,
      displayName, description, iconPath, toolCount,
      isAuthenticated, isConfigured (always true for admin-created instances)

    filterCounts in the response always reflects the counts for the current
    search query *before* applying auth_status, so the UI can display
    meaningful badge numbers on every filter chip.

    When ``toolsetType`` is set, results and ``filterCounts`` are scoped to that
    type only (still before ``authStatus`` is applied for counts).
    """
    user_context = _get_user_context(request)
    org_id = user_context["org_id"]
    user_id = user_context["user_id"]

    async def _fetch_user_auth(instance_id: str) -> dict[str, Any] | None:
        return await config_service.get_config(_get_user_auth_path(instance_id, user_id), default=None)

    return await _build_toolsets_list_response(
        request=request,
        org_id=org_id,
        personal_owner_id=None if scope == toolset_store.SCOPE_ORG else user_id,
        config_service=config_service,
        search=search,
        page=page,
        limit=limit,
        include_registry=include_registry,
        fetch_auth_for_instance=_fetch_user_auth,
        auth_status=auth_status,
        expose_non_oauth_auth=True,
        mask_non_oauth_auth=True,
        toolset_type_filter=toolset_type,
    )

async def get_authenticated_toolsets(
    user_id: str,
    org_id: str,
    config_service: ConfigurationService,
    registry: ToolsetRegistry,
    *,
    include_withdrawn: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """
    Helper method to get all authenticated toolsets for a user.
    Returns only toolsets where the user has completed authentication.

    ``include_withdrawn``: also the toolsets whose saved sign-in the vendor rejected and the harness withdrew
    (``deauthReason``), marked ``isAuthenticated: False`` with no auth blob, so a run that holds them keeps them
    listed as waiting for a reconnect instead of losing them (WP-64).

    Args:
        user_id: User ID
        org_id: Organization ID
        config_service: Configuration service for etcd access
        registry: Toolset registry instance

    Returns:
        ``(toolsets, auth_by_instance_id)`` — the auth blobs are returned
        rather than discarded because the agent chat handler needs the very
        same ``/services/toolsets/{instanceId}/{userId}`` values it would
        otherwise re-read once per toolset on every request.
    """

    # Load admin-created instances
    try:
        instances = await _load_toolset_instances(org_id, config_service)
    except (SecretUnavailable, ConfigStoreUnavailable):
        raise  # an unreadable or unreachable store is not "no toolsets"
    except Exception as e:
        error_class.log_failure(logger, "toolset.route.failed", e, op="load_instances")
        instances = []

    # Filter by org (safety check), then the user's own personal instances
    instances = [i for i in instances if i.get("orgId") == org_id]
    instances.extend(await toolset_store.load_user_instances(config_service, org_id, user_id))

    if not instances:
        return [], {}

    # Fetch user auth for all instances in parallel
    async def _fetch_user_auth(inst: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
        iid = inst.get("_id", "")
        try:
            path = _get_user_auth_path(iid, user_id)
            auth = await config_service.get_config(path, default=None, raise_on_error=True)
            return inst, auth
        except (SecretUnavailable, ConfigStoreUnavailable):
            raise
        except Exception:
            return inst, None

    results = await asyncio.gather(*[_fetch_user_auth(i) for i in instances])

    authenticated_toolsets = []
    auth_by_instance: dict[str, dict[str, Any]] = {}
    for inst, user_auth in results:
        # Only explicitly configured NONE toolsets need no credential record.
        auth_type = str(inst.get("authType") or "").strip().upper()
        authenticated = auth_type == "NONE" or bool(user_auth and user_auth.get("isAuthenticated", False))
        withdrawn = bool(include_withdrawn and user_auth and not authenticated and user_auth.get("deauthReason"))
        if not authenticated and not withdrawn:
            continue
        if auth_type == "NONE":
            # Preserve the stored scope used by downstream approval checks,
            # but discard stale credential/authentication state.
            auth_by_instance[inst.get("_id", "")] = {
                "isAuthenticated": True,
                "authType": "NONE",
                **(
                    {"scope": user_auth["scope"]}
                    if isinstance(user_auth, dict) and "scope" in user_auth
                    else {}
                ),
            }
        elif authenticated:
            auth_by_instance[inst.get("_id", "")] = user_auth

        toolset_type = inst.get("toolsetType", "")
        meta = registry.get_toolset_metadata(toolset_type)

        # Build tools list with full metadata
        tools = []
        if meta:
            for t in meta.get("tools", []):
                tools.append({
                    "name": t.get("name", ""),
                    "fullName": f"{toolset_type}.{t.get('name', '')}",
                    "description": t.get("description", ""),
                    "toolsetName": toolset_type,
                })

        authenticated_toolsets.append({
            "instanceId": inst.get("_id"),
            "name": toolset_type,
            "instanceName": inst.get("instanceName"),
            "toolsetType": toolset_type,
            "authType": inst.get("authType", "NONE"),
            "displayName": meta.get("display_name", toolset_type) if meta else toolset_type,
            "description": meta.get("description", "") if meta else "",
            "iconPath": meta.get("icon_path", "") if meta else "",
            "category": meta.get("category", "app") if meta else "app",
            "toolCount": len(tools),
            "tools": tools,
            "isAuthenticated": authenticated,
            "scope": toolset_store.instance_scope(inst),
            "createdAtTimestamp": inst.get("createdAtTimestamp"),
            "updatedAtTimestamp": inst.get("updatedAtTimestamp"),
        })

    return authenticated_toolsets, auth_by_instance

# ============================================================================
# User Authentication Against Instances
# ============================================================================

@router.post("/instances/{instance_id}/authenticate", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_WRITE, OAuthScopes.TOOLSET_WRITE))])
@inject
async def authenticate_toolset_instance(
    instance_id: str,
    request: Request,
    config_service: ConfigurationService = Depends(Provide[ConnectorAppContainer.config_service])
) -> dict[str, Any]:
    """
    User authenticates an admin-created toolset instance by providing credentials
    (API token, username/password, bearer token, etc.).
    For OAUTH type, this endpoint is not used - use /oauth/authorize instead.
    Stores credentials at /services/toolsets/{userId}/{instanceId}.
    """
    user_context = _get_user_context(request)
    org_id = user_context["org_id"]
    user_id = user_context["user_id"]

    # Verify instance exists
    instance = await _find_instance(instance_id, org_id, user_id, config_service)

    auth_type = (instance.get("authType") or "").upper()
    if auth_type == "OAUTH":
        raise HTTPException(
            status_code=HttpStatusCode.BAD_REQUEST.value,
            detail="For OAuth toolsets, use the /instances/{instance_id}/oauth/authorize endpoint to authenticate."
        )

    body_data = await request.body()
    body = _parse_request_json(body_data)
    auth = body.get("auth", {})

    if not auth:
        raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail="Credentials are required.")
    _refuse_undeclared_auth_fields(request, instance, auth)
    if any(is_redacted_placeholder(v) for v in auth.values()):
        raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail="A masked value cannot be saved. Enter the value again.")
    _refuse_unusable_settings(instance.get("toolsetType", ""), instance.get("authType", ""), auth)

    # Validate required fields based on auth type
    if auth_type == "API_TOKEN":
        token = _credential_text(auth.get("apiToken"))
        if not token:
            raise InvalidAuthConfigError("apiToken is required for API_TOKEN auth type")
    elif auth_type == "BASIC_AUTH":
        username = _credential_text(auth.get("username"))
        password = _credential_text(auth.get("password"))
        if not username or not password:
            raise InvalidAuthConfigError("username and password are required for BASIC_AUTH auth type")

    now = get_epoch_timestamp_in_ms()
    user_auth = {
        "isAuthenticated": True,
        "authType": auth_type,
        "instanceId": instance_id,
        "toolsetType": instance.get("toolsetType"),
        "auth": auth if auth else {},
        "credentials": {},
        "updatedAt": now,
        "updatedBy": user_id,
    }
    if toolset_store.is_personal(instance):
        # The approval gate reads this: a personal instance's tool rules are the user's own.
        user_auth["scope"] = toolset_store.SCOPE_PERSONAL

    try:
        await _save_auth_record(config_service, org_id, instance_id, user_id, user_auth, user_id=user_id)
    except (SecretUnavailable, ConfigConflict, ConfigStoreUnavailable):
        raise
    except Exception as e:
        raise HTTPException(status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail="Failed to save credentials.") from e

    return {"status": "success", "message": "Toolset authenticated successfully.", "isAuthenticated": True}

@router.put("/instances/{instance_id}/credentials", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_WRITE, OAuthScopes.TOOLSET_WRITE))])
@inject
async def update_toolset_credentials(
    instance_id: str,
    request: Request,
    config_service: ConfigurationService = Depends(Provide[ConnectorAppContainer.config_service])
) -> dict[str, Any]:
    """
    Update the current user's credentials for a toolset instance.
    This is used for non-OAuth types to update credentials without re-authenticating.
    For OAuth types, use the reauthenticate endpoint to clear credentials and start a new OAuth flow.
    """
    user_context = _get_user_context(request)
    user_id = user_context["user_id"]

    body_data = await request.body()
    body = _parse_request_json(body_data)
    auth = body.get("auth", {})

    if not auth:
        raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail="Credentials are required.")
    instance = await _instance_for_credential_update(instance_id, user_context["org_id"], config_service, user_id)
    _refuse_undeclared_auth_fields(request, instance, auth)
    _refuse_unusable_settings(instance.get("toolsetType", ""), instance.get("authType", ""), auth)

    org_id = current_org_id()
    records = legacy_records(config_service)

    def apply(existing_auth: Any) -> Any:  # noqa: ANN401
        if not existing_auth or not isinstance(existing_auth, dict):
            raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="No existing credentials found for this instance. Please authenticate first.")

        sent = _with_omitted_fields_kept(request, instance, auth, existing_auth.get("auth"))
        kept = sent
        # GET /my-toolsets lists the user's secrets masked, and the edit form sends the mask back.
        if any(is_redacted_placeholder(v) for v in sent.values()):
            kept = _keep_stored_secrets(
                sent,
                existing_auth.get("auth"),
                _declared_destination_fields(request, instance.get("toolsetType", ""), instance.get("authType", "")),
                _declared_field_defaults(request, instance.get("toolsetType", ""), instance.get("authType", "")),
            )
        return {**existing_auth, "auth": kept, "updatedAt": get_epoch_timestamp_in_ms(), "updatedBy": user_id}

    try:
        await records.update("toolset", org_id, instance_id, user_id, apply, user_id=user_id)
    except (HTTPException, SecretUnavailable, ConfigConflict):
        raise
    except Exception as e:
        raise HTTPException(status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail="Failed to update credentials.") from e

    return {"status": "success", "message": "Credentials updated successfully."}


async def _remove_credentials(
    config_service: ConfigurationService, instance_id: str, owner_id: str, user_id: str, failure: str,
) -> None:
    """Disconnects ``owner_id`` (a user or an agent) from the instance. A store that kept the credential or could not
    answer is a 503 (asked again), any other failure a 500 with ``failure``: never a success over a stored credential."""
    try:
        await legacy_records(config_service).remove("toolset", current_org_id(), instance_id, owner_id, user_id=user_id)
    except Exception as e:
        raise_if_unavailable(e)
        raise HTTPException(status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail=failure) from e


@router.delete("/instances/{instance_id}/credentials", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_WRITE, OAuthScopes.TOOLSET_DELETE))])
@inject
async def remove_toolset_credentials(
    instance_id: str,
    request: Request,
    config_service: ConfigurationService = Depends(Provide[ConnectorAppContainer.config_service])
) -> dict[str, Any]:
    """Remove the current user's credentials for a toolset instance."""
    user_context = _get_user_context(request)
    user_id = user_context["user_id"]

    auth_path = _get_user_auth_path(instance_id, user_id)

    # Cancel refresh task before deleting credentials to prevent errors
    try:
        from app.connectors.core.base.token_service.startup_service import (
            startup_service,
        )
        refresh_service = startup_service.get_toolset_token_refresh_service()
        if refresh_service:
            refresh_service.cancel_refresh_task(auth_path)
    except Exception as e:
        error_class.log_failure(logger, "toolset.route.failed", e, op="cancel_refresh")

    await _remove_credentials(config_service, instance_id, user_id, user_id, "Failed to remove credentials.")

    return {"status": "success", "message": "Credentials removed successfully."}


@router.post("/instances/{instance_id}/reauthenticate", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_WRITE, OAuthScopes.TOOLSET_WRITE))])
@inject
async def reauthenticate_toolset_instance(
    instance_id: str,
    request: Request,
    config_service: ConfigurationService = Depends(Provide[ConnectorAppContainer.config_service])
) -> dict[str, Any]:
    """
    Clear the user's OAuth tokens for an instance, requiring a new OAuth flow.
    For non-OAuth types, clears all credentials.
    """
    user_context = _get_user_context(request)
    org_id = user_context["org_id"]
    user_id = user_context["user_id"]

    # Verify instance exists
    await _find_instance(instance_id, org_id, user_id, config_service)

    auth_path = _get_user_auth_path(instance_id, user_id)

    # Cancel refresh task before deleting credentials to prevent errors
    try:
        from app.connectors.core.base.token_service.startup_service import (
            startup_service,
        )
        refresh_service = startup_service.get_toolset_token_refresh_service()
        if refresh_service:
            refresh_service.cancel_refresh_task(auth_path)
    except Exception as e:
        error_class.log_failure(logger, "toolset.route.failed", e, op="cancel_refresh")

    await _remove_credentials(config_service, instance_id, user_id, user_id, "Failed to clear credentials.")

    return {"status": "success", "message": "Credentials cleared. Please re-authenticate."}


# ============================================================================
# OAuth Flow for Instances
# ============================================================================

def _own_oauth_app(instance: dict[str, Any]) -> dict[str, Any]:
    """A personal instance's OAuth app, the client its owner entered on it, shaped like an org
    app's record (``{"config": {...}}``)."""
    own = instance.get("auth") or {}
    if not _credential_text(own.get("clientId")) or not _credential_text(own.get("clientSecret")):
        raise OAuthConfigError("This action has no OAuth client ID and secret. Edit the action to add them.")
    return {"config": dict(own)}


@router.get("/instances/{instance_id}/oauth/authorize", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_WRITE, OAuthScopes.TOOLSET_READ))])
@inject
async def get_instance_oauth_authorization_url(
    instance_id: str,
    request: Request,
    base_url: str | None = Query(None),
    *,
    desktop: Annotated[bool, Query()] = False,
    config_service: ConfigurationService = Depends(Provide[ConnectorAppContainer.config_service])
) -> dict[str, Any]:
    """
    Get the OAuth authorization URL for a toolset instance.
    Reads OAuth client credentials from the instance's linked OAuth config.
    """
    user_context = _get_user_context(request)
    org_id = user_context["org_id"]
    user_id = user_context["user_id"]

    # Load instance
    instance = await _find_instance(instance_id, org_id, user_id, config_service)

    auth_type = instance.get("authType", "")
    if auth_type != "OAUTH":
        raise OAuthConfigError(f"Instance '{instance_id}' uses {auth_type} authentication, not OAuth.")

    oauth_config_id = instance.get("oauthConfigId")
    toolset_type = instance.get("toolsetType", "")

    if toolset_store.is_personal(instance):
        oauth_cfg = _own_oauth_app(instance)
    elif not oauth_config_id:
        raise OAuthConfigError(
            f"Instance '{instance_id}' has no OAuth configuration linked. "
            "Please ask an administrator to update the instance with OAuth credentials."
        )
    else:
        # Load OAuth config — walks inheritance in EE so child orgs can use parent configs
        oauth_cfg = await _resolve_oauth_config_for_flow(toolset_type, oauth_config_id, org_id, config_service, request)
        if not oauth_cfg:
            raise OAuthConfigError(
                f"OAuth configuration '{oauth_config_id}' not found for toolset '{toolset_type}'. "
                f"This can happen if the admin deleted or changed the OAuth configuration. "
                f"Please contact your administrator to reconfigure this toolset instance."
            )

    auth_config = {
        "type": "OAUTH",
        **oauth_cfg.get("config", {}),
    }

    registry = _get_registry(request)
    base_url = await resolve_oauth_base_url(config_service, base_url)
    oauth_flow_config = await _build_oauth_config(auth_config, toolset_type, registry, base_url, request)

    # Generate authorization URL using etcd path for token storage
    user_auth_path = _get_user_auth_path(instance_id, user_id)
    oauth_config_obj = get_oauth_config(oauth_flow_config)
    if not oauth_config_obj.scope and oauth_flow_config.get("scopes"):
        oauth_config_obj.scope = " ".join(oauth_flow_config["scopes"])

    oauth_provider = OAuthProvider(
        config=oauth_config_obj,
        configuration_service=config_service,
        credentials_path=user_auth_path
    )

    try:
        auth_url = await oauth_provider.start_authorization()
        if not auth_url:
            raise OAuthConfigError("OAuth provider returned empty authorization URL")

        parsed_url = urlparse(auth_url)
        query_params = parse_qs(parsed_url.query)

        if "token_access_type" in query_params and query_params["token_access_type"] in [["None"], [None], ["null"], [""]]:
                del query_params["token_access_type"]

        original_state = query_params.get("state", [None])[0]
        if not original_state:
            raise OAuthConfigError("OAuth state parameter is missing from authorization URL")

        encoded_state = mark_desktop_state(
            _encode_state_with_instance(original_state, instance_id, user_id), desktop=desktop
        )
        query_params["state"] = [encoded_state]

        final_url = f"{parsed_url.scheme}://{parsed_url.netloc}{parsed_url.path}?{urlencode(query_params, doseq=True)}"

        return {"success": True, "authorizationUrl": final_url, "state": encoded_state}
    except (OAuthConfigError, InvalidAuthConfigError):
        raise
    except Exception as e:
        raise HTTPException(status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail="Failed to generate OAuth authorization URL.") from e
    finally:
        await oauth_provider.close()


async def _notify_toolset_auth_error(
    notification_service: Any,
    org_id: str,
    user_id: str,
    toolset_type: str,
    message: str,
    title: str | None = None,
) -> None:
    """Publish a user-visible auth-error notification for the toolset setup.
    ``title`` defaults to a per-toolset heading; callers may override it.
    Best-effort: never raises."""
    if not notification_service:
        return
    try:
        resolved_title = title or f"{(toolset_type or 'Toolset').capitalize()} action needs attention"
        await notification_service.publish_notification(
            org_id=str(org_id or ""),
            origin=NotificationOrigin.AI,
            type=NotificationType.TOOLSET_AUTH_ERROR,
            severity=NotificationSeverity.ERROR,
            title=resolved_title,
            message=message,
            recipient_user_ids=[user_id] if user_id else None,
        )
    except Exception as e:
        error_class.log_failure(logger, "toolset.route.failed", e, op="notify_setup_error", include_error_text=False)


async def _validate_toolset_oauth_setup(
    *,
    toolset_type: str,
    access_token: str,
    oauth_cfg: dict,
    config_service: Any,
    notification_service: Any,
    org_id: str,
    user_id: str,
    instance_id: str,
    base_url: str,
) -> dict[str, Any] | None:
    """Run the toolset factory's optional setup validation after OAuth.

    Returns an error-response dict to return from the callback when the factory rejects
    the just-authenticated setup (e.g. a multi-site OAuth app) — after notifying the user
    and logging — otherwise ``None`` to continue. Best-effort: a lookup or validation
    failure is logged and treated as valid, never blocking OAuth completion. The route
    stays generic; the factory decides what (if anything) makes a setup unusable."""
    # Lazy imports: toolsets → factories → clients → toolsets is a circular dependency.
    from app.agents.tools.factories.base import ToolsetAuthError

    setup_error_msg = None
    setup_error_title = None
    try:
        from app.agents.tools.factories.registry import ClientFactoryRegistry
        factory = ClientFactoryRegistry.get_factory((toolset_type or "").lower())
        if factory is not None:
            await factory.test_connection(
                access_token=access_token,
                auth_config=oauth_cfg.get("config") or {},
                config_service=config_service,
                logger=logger,
            )
    except ToolsetAuthError as e:
        setup_error_msg = str(e)  # user-written message
        setup_error_title = e.title  # factory-supplied notification heading
    except Exception as e:
        error_class.log_failure(logger, "toolset.route.failed", e, op="validate_setup", include_error_text=False, toolset_type=toolset_type)

    if not setup_error_msg:
        return None

    await _notify_toolset_auth_error(
        notification_service, org_id, user_id, toolset_type, setup_error_msg,
        title=setup_error_title,
    )
    return {
        "success": False,
        "error": "toolset_setup_error",
        "error_message": setup_error_msg,
        "redirect_url": f"{base_url}/tools?oauth_error=toolset_setup_error",
    }


@router.get("/oauth/callback", response_model=None, dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ, OAuthScopes.TOOLSET_WRITE))])
@inject
async def handle_toolset_oauth_callback(
    request: Request,
    code: str | None = Query(None),
    state: str | None = Query(None),
    error: str | None = Query(None),
    base_url: str | None = Query(None),
    config_service: ConfigurationService = Depends(Provide[ConnectorAppContainer.config_service]),
    notification_service: Any = Depends(Provide[ConnectorAppContainer.connector_notification_service]),
) -> dict[str, Any]:
    """Handle OAuth callback for toolset instance authentication."""
    base_url = await resolve_oauth_base_url(config_service, base_url)
    state = strip_desktop_state(state)

    if error and error not in ["null", "undefined", "None", ""]:
        # The raw parameter is unauthenticated input: only a known code reaches the line.
        add_request_log_fields(request, oauth_error=authorization_error_code(error))
        mark_request_failure(request, None, error_class=authorization_error_class(error), reason="provider_error")
        return {"success": False, "error": error, "redirect_url": f"{base_url}/tools?oauth_error={error}"}

    if not code or not state:
        mark_request_failure(request, None, error_class="bad_request", reason="missing_parameters")
        return {"success": False, "error": "missing_parameters", "redirect_url": f"{base_url}/tools?oauth_error=missing_parameters"}

    # Set before the raises whose OAuthConfigError alone can't say why (the body's error is its class name).
    failure_class: str | None = None
    try:
        user_context = _get_user_context(request)
        user_id = user_context["user_id"]
        org_id = user_context["org_id"]

        state_data = _decode_state_with_instance(state)
        original_state = state_data["state"]
        instance_id = state_data["instance_id"]
        state_user_id = state_data["user_id"]
        is_agent_flow = state_data.get("is_agent", False)

        # For regular user flows, validate that the callback user matches the initiating user.
        # For agent flows, the state carries the agentKey (not a user ID), so we skip that
        # check — but we DO verify the currently authenticated user has edit access to the
        # agent. This prevents any authenticated user from completing an agent OAuth flow
        # that they did not initiate or do not have permission to manage.
        if not is_agent_flow:
            if state_user_id != user_id:
                raise HTTPException(status_code=HttpStatusCode.FORBIDDEN.value, detail="OAuth callback user mismatch.")
        else:
            agent_key_from_state = state_user_id
            try:
                await _require_agent_edit_access(agent_key_from_state, request)
            except HTTPException as auth_exc:
                # A JSON answer, not a redirect: the Node API calls this with
                # fetch, which would follow a redirect to the caller's base_url.
                # 404 is what the check answers for "no access" as well as a
                # missing agent, so it gets the permission message too.
                if auth_exc.status_code in (403, 404):
                    err_param = "agent_permission_denied"
                    err_message = (
                        "You don't have permission to connect tools for this agent. "
                        "Ask the agent's owner to give you edit access, then try again."
                    )
                elif auth_exc.status_code == 401:
                    err_param = "agent_auth_error"
                    err_message = "We couldn't verify your account. Sign out and back in, then try again."
                elif auth_exc.status_code == 400:
                    err_param = "agent_auth_error"
                    err_message = str(auth_exc.detail)
                else:
                    err_param = "agent_auth_error"
                    err_message = "We couldn't check your access to this agent. Please try again."
                mark_request_failure(
                    request, auth_exc, error_class="forbidden" if auth_exc.status_code in (403, 404) else None,
                    reason=err_param, include_error_text=False,
                )
                return {
                    "success": False,
                    "error": err_param,
                    "error_message": err_message,
                    "redirect_url": f"{base_url}/tools?oauth_error={err_param}",
                }

        # Load instance: an agent's sign-in only ever reaches org instances.
        instance = await _find_instance(instance_id, org_id, None if is_agent_flow else user_id, config_service)
        # Bound only once found: the state is the caller's own text (as the connector callback, router.py).
        bind_request_log_fields(request, toolset_id=instance["_id"], agent_id=state_user_id if is_agent_flow else None)
        personal = toolset_store.is_personal(instance)

        toolset_type = instance.get("toolsetType", "")
        oauth_config_id = instance.get("oauthConfigId")

        if personal:
            oauth_cfg = _own_oauth_app(instance)
        elif not oauth_config_id:
            failure_class = "misconfigured"
            raise OAuthConfigError("Instance has no OAuth configuration.")
        else:
            oauth_cfg = await _resolve_oauth_config_for_flow(toolset_type, oauth_config_id, org_id, config_service, request)
            if not oauth_cfg:
                failure_class = "misconfigured"
                raise OAuthConfigError(f"OAuth configuration '{oauth_config_id}' not found.")

        auth_config = {"type": "OAUTH", **oauth_cfg.get("config", {})}
        registry = _get_registry(request)
        oauth_flow_config = await _build_oauth_config(auth_config, toolset_type, registry, base_url, request)

        # Determine where to store the credentials: agent path or user path.
        if is_agent_flow:
            # state_user_id carries the agentKey for agent OAuth flows
            agent_key_from_state = state_user_id
            auth_storage_path = _get_agent_auth_path(instance_id, agent_key_from_state)
            # Read before the code is spent and the tokens are written: a role that cannot be read then
            # fails the callback without leaving new tokens under the previous setByAdmin.
            setter_is_admin = await credential_setter_is_admin(request)
            await retire_tool_confirmation(config_service, agent_key_from_state, by_admin=setter_is_admin)
            # Stored with the tokens, in the provider's one write: the gate reads these fields to decide whether a
            # confirmation covers the tokens beside them.
            sign_in_fields = {
                "setByAdmin": setter_is_admin,
                agent_tool_confirmation.CREDENTIAL_VERSION: agent_tool_confirmation.new_credential_version(),
            }
        else:
            auth_storage_path = _get_user_auth_path(instance_id, user_id)
            sign_in_fields = None

        oauth_config_obj = get_oauth_config(oauth_flow_config)
        oauth_provider = OAuthProvider(
            config=oauth_config_obj,
            configuration_service=config_service,
            credentials_path=auth_storage_path,
            sign_in_fields=sign_in_fields,
        )

        try:
            token = await oauth_provider.handle_callback(code, original_state)
        finally:
            await oauth_provider.close()

        if not token or not token.access_token:
            failure_class = "upstream_5xx"  # the provider answered without an access token
            raise OAuthConfigError("Failed to exchange authorization code for access token")
        replayed = oauth_provider.replayed_sign_in if is_agent_flow else None
        if isinstance(replayed, dict):
            # The same callback again (its route write failed after the tokens were saved): this one's fields were
            # never stored, so it completes the sign-in that spent the code, under that sign-in's setter and version.
            sign_in_fields = replayed
            setter_is_admin = replayed.get("setByAdmin") is True

        # Optional setup validation: reject an unusable, just-authenticated setup (e.g.
        # a multi-site OAuth app) with an actionable error + notification, instead of a
        # cryptic failure the first time the agent uses the tool. Best-effort — never
        # blocks OAuth completion.
        setup_error_response = await _validate_toolset_oauth_setup(
            toolset_type=toolset_type,
            access_token=token.access_token,
            oauth_cfg=oauth_cfg,
            config_service=config_service,
            notification_service=notification_service,
            org_id=org_id,
            user_id=user_id,
            instance_id=instance_id,
            base_url=base_url,
        )
        if setup_error_response is not None:
            mark_request_failure(request, None, error_class="misconfigured", reason="toolset_setup_error")
            return setup_error_response

        # Update auth record (user or agent depending on flow). A failed read or write reaches
        # the outer except: a record without isAuthenticated must not be reported as connected.
        superseded = False

        def apply_callback(current: Any) -> Any:  # noqa: ANN401
            nonlocal superseded
            if is_agent_flow and agent_tool_confirmation.credential_account(current).version != str(
                (sign_in_fields or {}).get(agent_tool_confirmation.CREDENTIAL_VERSION) or ""
            ):
                # Another sign-in (or a disconnect) replaced the record since this one's tokens were written: its
                # setter and version describe the tokens beside them, and this callback's must not be put over them.
                superseded = True
                return NO_CHANGE
            superseded = False
            updated_auth = dict(current) if isinstance(current, dict) else {}
            updated_auth["isAuthenticated"] = True
            updated_auth["authType"] = "OAUTH"
            updated_auth["instanceId"] = instance_id
            updated_auth["toolsetType"] = toolset_type
            updated_auth["orgId"] = org_id
            # Store current instance's oauthConfigId (from callback flow, not stale data)
            # This ensures we always have the CURRENT config, handling admin config switches.
            # A personal instance has none: token refresh then reads the client on the instance.
            if personal:
                updated_auth.pop("oauthConfigId", None)
                updated_auth["scope"] = toolset_store.SCOPE_PERSONAL
            else:
                updated_auth["oauthConfigId"] = oauth_config_id
            instance_inherited = instance.get("inheritedFromOrgId")
            if instance_inherited:
                updated_auth["inheritedFromOrgId"] = instance_inherited
            elif "inheritedFromOrgId" in updated_auth:
                del updated_auth["inheritedFromOrgId"]
            updated_auth["updatedAt"] = get_epoch_timestamp_in_ms()
            if is_agent_flow:
                updated_auth["agentKey"] = agent_key_from_state
                updated_auth.update(sign_in_fields or {})
            else:
                updated_auth["updatedBy"] = user_id
            return updated_auth

        await legacy_records(config_service).update(
            "toolset", org_id, instance_id, agent_key_from_state if is_agent_flow else user_id, apply_callback,
            user_id=user_id,
        )
        if superseded:
            log_event(logger, "toolset.oauth_callback_superseded", toolset_id=instance_id, agent_key=agent_key_from_state)
            return {
                "success": True,
                "redirect_url": f"{base_url}/tools?oauth_success=true&instance_id={instance_id}"
            }
        if is_agent_flow:
            await retire_stale_tool_confirmation(
                config_service, agent_key_from_state, instance_id,
                str((sign_in_fields or {}).get(agent_tool_confirmation.CREDENTIAL_VERSION) or ""),
                by_admin=setter_is_admin,
            )

        # Schedule token refresh
        try:
            from app.connectors.core.base.token_service.startup_service import (
                startup_service,
            )
            refresh_service = startup_service.get_toolset_token_refresh_service()
            if refresh_service:
                await refresh_service.schedule_token_refresh(auth_storage_path, toolset_type, token)
        except Exception as e:
            error_class.log_failure(logger, "toolset.route.failed", e, op="schedule_refresh")

        return {
            "success": True,
            "redirect_url": f"{base_url}/tools?oauth_success=true&instance_id={instance_id}"
        }

    except (ToolsetError, OAuthConfigError, InvalidAuthConfigError) as e:
        error_detail = getattr(e, 'detail', str(e))
        mark_request_failure(
            request, e, error_class=failure_class, reason=type(e).__name__, include_error_text=False,
        )
        return {
            "success": False,
            "error": type(e).__name__,
            "error_message": error_detail or "OAuth configuration error. Please contact your administrator.",
            "redirect_url": f"{base_url}/tools?oauth_error={type(e).__name__}"
        }
    except ConfigStoreUnavailable as e:
        # An HTTPException too, but the store being down is no refusal of the caller: they may simply try again.
        mark_request_failure(request, e, reason="server_error", include_error_text=False)
        return {
            "success": False,
            "error": "server_error",
            "error_message": "Your sign-in couldn't be saved. Please try connecting again.",
            "redirect_url": f"{base_url}/tools?oauth_error=server_error"
        }
    except HTTPException as e:
        mark_request_failure(request, e, reason="auth_failed", include_error_text=False)
        return {
            "success": False,
            "error": "auth_failed",
            "error_message": "Authentication failed. You may not have permission to complete this action.",
            "redirect_url": f"{base_url}/tools?oauth_error=auth_failed"
        }
    except Exception as e:
        mark_request_failure(
            request, e, error_class=token_endpoint_error_class(e), reason="server_error", include_error_text=False,
        )
        error_message = extract_oauth_error_message(e)
        return {
            "success": False,
            "error": "server_error",
            "error_message": error_message,
            "redirect_url": f"{base_url}/tools?oauth_error=server_error"
        }


# ============================================================================
# OAuth Configs for Toolset Types (Admin Management)
# ============================================================================

@router.get("/oauth-configs/{toolset_type}", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ, OAuthScopes.TOOLSET_READ))])
@inject
async def list_toolset_oauth_configs(
    toolset_type: str,
    request: Request,
    config_service: ConfigurationService = Depends(Provide[ConnectorAppContainer.config_service])
) -> dict[str, Any]:
    """
    List OAuth configurations for a toolset type.
    Admins see all fields including clientSecret. Non-admins see only basic metadata.
    """
    user_context = _get_user_context(request)
    org_id = user_context["org_id"]
    is_admin = await _check_user_is_admin(
        user_context["user_id"], request, config_service
    )

    resolver = _get_oauth_config_resolver(request)
    configs_from_resolver = False
    if resolver is not None:
        try:
            configs = await resolver.resolve_all(
                path=_get_toolset_oauth_config_path(toolset_type),
                org_id=org_id,
                inheritance_flag="toolsets",
            )
            configs_from_resolver = True
        except (SecretUnavailable, ConfigStoreUnavailable):
            raise
        except Exception as e:
            error_class.log_failure(logger, "toolset.route.failed", e, op="resolve_inherited_oauth_configs")
            configs = await _get_oauth_configs_for_type(toolset_type, config_service)
    else:
        configs = await _get_oauth_configs_for_type(toolset_type, config_service)

    org_configs = []
    for cfg in configs:
        cfg_org = cfg.get("orgId")
        if not configs_from_resolver and cfg_org != org_id:
            continue
        is_inherited = bool(cfg_org and cfg_org != org_id)
        entry: dict[str, Any] = {k: v for k, v in cfg.items() if k != "config"}
        entry["inherited"] = is_inherited
        if is_admin:
            cfg_data = cfg.get("config", {}) or {}
            entry.update(
                mask_oauth_secrets(
                    cfg_data, is_inherited=is_inherited, reveal=can_reveal_secrets(request)
                )
            )
            if "clientSecret" in cfg_data:
                entry["clientSecretSet"] = bool(cfg_data["clientSecret"])
        org_configs.append(entry)

    return {"status": "success", "oauthConfigs": org_configs, "total": len(org_configs)}


@router.put("/oauth-configs/{toolset_type}/{oauth_config_id}", dependencies=[Depends(require_interactive_session), Depends(require_scopes(OAuthScopes.CONNECTOR_WRITE, OAuthScopes.TOOLSET_WRITE))])
@inject
async def update_toolset_oauth_config(
    toolset_type: str,
    oauth_config_id: str,
    request: Request,
    config_service: ConfigurationService = Depends(Provide[ConnectorAppContainer.config_service])
) -> dict[str, Any]:
    """
    Admin updates an OAuth configuration for a toolset type.
    After update, all instances referencing this oauth_config_id have their
    authenticated users deauthenticated in parallel.
    """
    user_context = _get_user_context(request)
    is_admin = await _check_user_is_admin(
        user_context["user_id"], request, config_service
    )
    if not is_admin:
        raise HTTPException(status_code=HttpStatusCode.FORBIDDEN.value, detail="Only administrators can update OAuth configurations.")

    org_id = user_context["org_id"]
    user_id = user_context["user_id"]

    body_data = await request.body()
    body = _parse_request_json(body_data)

    cfg = await _get_oauth_config_by_id(toolset_type, oauth_config_id, org_id, config_service)
    if not cfg:
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="OAuth configuration not found.")

    base_url = await resolve_oauth_base_url(config_service, text_field(body, "baseUrl"))

    auth_config = _validate_dict(body.get("authConfig"), "authConfig")
    auth_config["type"] = "OAUTH"

    # Read before changing the app: an unreadable list must fail the update, not sign nobody out.
    instances = await _load_toolset_instances(org_id, config_service)

    registry = _get_registry(request)
    new_oauth_id = await _create_or_update_toolset_oauth_config(
        toolset_type=toolset_type,
        auth_config=auth_config,
        instance_name=cfg.get("oauthInstanceName", oauth_config_id),
        user_id=user_id,
        org_id=org_id,
        config_service=config_service,
        registry=registry,
        base_url=base_url,
        oauth_config_id=oauth_config_id,
    )

    # Deauthenticate all users of all instances using this OAuth config (parallel)
    affected_instances = [i for i in instances if i.get("oauthConfigId") == oauth_config_id and i.get("orgId") == org_id]

    total_deauthed = 0
    if affected_instances:
        deauth_results = await asyncio.gather(
            *[_deauth_all_instance_users(inst["_id"], config_service, org_id) for inst in affected_instances],
            return_exceptions=True
        )
        for r in deauth_results:
            if isinstance(r, int):
                total_deauthed += r

    msg = "OAuth configuration updated."
    if total_deauthed > 0:
        msg += f" {total_deauthed} user(s) across {len(affected_instances)} instance(s) have been deauthenticated and must re-authenticate."

    return {"status": "success", "oauthConfigId": new_oauth_id, "message": msg, "deauthenticatedUserCount": total_deauthed}


@router.delete("/oauth-configs/{toolset_type}/{oauth_config_id}", dependencies=[Depends(require_interactive_session), Depends(require_scopes(OAuthScopes.CONNECTOR_DELETE, OAuthScopes.TOOLSET_DELETE))])
@inject
async def delete_toolset_oauth_config(
    toolset_type: str,
    oauth_config_id: str,
    request: Request,
    config_service: ConfigurationService = Depends(Provide[ConnectorAppContainer.config_service])
) -> dict[str, Any]:
    """
    Admin deletes an OAuth configuration for a toolset type.
    SAFE DELETE: Rejected if any toolset instance references this OAuth config.
    """
    user_context = _get_user_context(request)
    is_admin = await _check_user_is_admin(
        user_context["user_id"], request, config_service
    )
    if not is_admin:
        raise HTTPException(status_code=HttpStatusCode.FORBIDDEN.value, detail="Only administrators can delete OAuth configurations.")

    org_id = user_context["org_id"]

    cfg = await _get_oauth_config_by_id(toolset_type, oauth_config_id, org_id, config_service)
    if not cfg:
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="OAuth configuration not found.")

    # Safe-delete: reject if any instance references this oauth config
    instances = await _load_toolset_instances(org_id, config_service)

    using_instances = [i for i in instances if i.get("oauthConfigId") == oauth_config_id and i.get("orgId") == org_id]
    if using_instances:
        names = ", ".join(
            f"'{i.get('instanceName', i.get('_id'))}'"
            for i in using_instances[:MAX_AGENT_NAMES_DISPLAY]
        )
        if len(using_instances) > MAX_AGENT_NAMES_DISPLAY:
            names += f" and {len(using_instances) - MAX_AGENT_NAMES_DISPLAY} more"
        raise HTTPException(
            status_code=HttpStatusCode.CONFLICT.value,
            detail=(
                f"Cannot delete OAuth configuration: it is referenced by {len(using_instances)} "
                f"toolset instance(s) ({names}). Update or delete those instances first."
            )
        )

    # Remove from the list
    path = _get_toolset_oauth_config_path(toolset_type)
    try:
        await config_service.update_config(
            path, lambda current: [c for c in _as_list(current) if c.get("_id") != oauth_config_id], default=[]
        )
    except (SecretUnavailable, ConfigConflict, ConfigStoreUnavailable):
        raise
    except Exception as e:
        raise HTTPException(status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail="Failed to delete OAuth configuration.") from e

    return {"status": "success", "message": "OAuth configuration deleted successfully."}


# ============================================================================
# Instance Status Endpoint
# ============================================================================

@router.get("/instances/{instance_id}/status", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ, OAuthScopes.TOOLSET_READ))])
@inject
async def get_instance_status(
    instance_id: str,
    request: Request,
    config_service: ConfigurationService = Depends(Provide[ConnectorAppContainer.config_service])
) -> dict[str, Any]:
    """Get authentication status for a specific toolset instance for the current user."""
    user_context = _get_user_context(request)
    org_id = user_context["org_id"]
    user_id = user_context["user_id"]

    # Verify instance exists
    instance = await _find_instance(instance_id, org_id, user_id, config_service)

    user_auth = await await_or_503(read_oauth_config(config_service, _get_user_auth_path(instance_id, user_id)))

    return {
        "status": "success",
        "instanceId": instance_id,
        "instanceName": instance.get("instanceName"),
        "toolsetType": instance.get("toolsetType"),
        "authType": instance.get("authType"),
        "isConfigured": True,
        "isAuthenticated": (
            str(instance.get("authType") or "").strip().upper() == "NONE"
            or bool(user_auth and user_auth.get("isAuthenticated", False))
        ),
    }


_GITHUB_TOOLSET = "github"


async def _github_token(instance_id: str, request: Request, config_service: ConfigurationService) -> str:
    """The caller's own token for a GitHub toolset instance they may use (GIT-FLOW repository picker).

    404 for an instance that is not theirs or the org's, or not a GitHub one; 409 when they are not signed in."""
    user_context = _get_user_context(request)
    user_id = user_context["user_id"]
    instance = await _find_instance(instance_id, current_org_id(), user_id, config_service)
    if str(instance.get("toolsetType") or "").strip().lower() != _GITHUB_TOOLSET:
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail=not_found("This GitHub connection"))
    user_auth = await await_or_503(read_oauth_config(config_service, _get_user_auth_path(instance_id, user_id)))
    credentials = user_auth.get("credentials") if isinstance(user_auth, dict) else None
    token = credentials.get("access_token") if isinstance(credentials, dict) else None
    if not (isinstance(user_auth, dict) and user_auth.get("isAuthenticated")) or not isinstance(token, str) or not token:
        raise HTTPException(
            status_code=HttpStatusCode.CONFLICT.value, detail="Sign in to this GitHub connection first."
        )
    return token


def _github_failed(exc: repository_picker.GitHubListingFailed) -> HTTPException:
    detail = (
        "GitHub did not accept the saved sign-in. Reconnect GitHub, then try again."
        if exc.status in (HttpStatusCode.UNAUTHORIZED.value, HttpStatusCode.FORBIDDEN.value)
        else "GitHub could not be reached. Try again in a moment."
    )
    return HTTPException(status_code=HttpStatusCode.BAD_GATEWAY.value, detail=detail)


@router.get(
    "/instances/{instance_id}/github/repositories", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ, OAuthScopes.TOOLSET_READ))]
)
@inject
async def list_github_repositories(
    instance_id: str,
    request: Request,
    search: str | None = Query(None, max_length=200),
    page: int = Query(1, ge=1, le=1000),
    config_service: ConfigurationService = Depends(Provide[ConnectorAppContainer.config_service]),
) -> dict[str, Any]:
    """GIT-FLOW (WP-26) repository picker: the repositories the caller's own sign-in sees, matched by ``search``."""
    token = await _github_token(instance_id, request, config_service)
    try:
        listing = await repository_picker.list_repositories(token, search=search, page=page)
    except repository_picker.GitHubListingFailed as exc:
        raise _github_failed(exc) from None
    except repository_picker.RepositoryNotFound:
        raise HTTPException(status_code=HttpStatusCode.BAD_GATEWAY.value, detail="GitHub answered no list.") from None
    return listing.wire()


@router.get(
    "/instances/{instance_id}/github/branches", dependencies=[Depends(require_scopes(OAuthScopes.CONNECTOR_READ, OAuthScopes.TOOLSET_READ))]
)
@inject
async def list_github_branches(
    instance_id: str,
    request: Request,
    repository: str = Query(..., max_length=201),
    config_service: ConfigurationService = Depends(Provide[ConnectorAppContainer.config_service]),
) -> dict[str, Any]:
    """GIT-FLOW (WP-26) repository picker: one repository's branches, its default first."""
    if not repository_picker.repository_name_ok(repository):
        raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail="Name a repository as owner/name.")
    token = await _github_token(instance_id, request, config_service)
    try:
        branches = await repository_picker.list_branches(token, repository)
    except repository_picker.GitHubListingFailed as exc:
        raise _github_failed(exc) from None
    except repository_picker.RepositoryNotFound:
        raise HTTPException(
            status_code=HttpStatusCode.NOT_FOUND.value, detail="This GitHub connection cannot see that repository."
        ) from None
    return {"branches": branches}


# ============================================================================
# Agent-Scoped Toolset Routes
# ============================================================================
# Service account agents have their own per-agent credentials stored at:
#   /services/toolsets/{instanceId}/{agentKey}
# These endpoints allow users with edit access to the agent to manage
# agent-level toolset authentication (authenticate, update, remove, reauthenticate, OAuth).
# ============================================================================

def _get_agent_auth_path(instance_id: str, agent_key: str) -> str:
    """
    Etcd path for an agent's credentials for a specific toolset instance.
    Path: /services/toolsets/{instanceId}/{agentKey}
    Same format as _get_user_auth_path but keyed by agentKey.
    """
    return f"/services/toolsets/{instance_id}/{agent_key}"


def _empty_toolsets_response(page: int, limit: int) -> dict[str, Any]:
    return {
        "status": "success",
        "instanceToolIds": instance_tool_ids_enabled(),
        "toolsets": [],
        "pagination": {
            "page": page,
            "limit": limit,
            "total": 0,
            "totalPages": 0,
            "hasNext": False,
            "hasPrev": False,
        },
        "filterCounts": {"all": 0, "authenticated": 0, "notAuthenticated": 0},
    }


async def _build_toolsets_list_response(
    *,
    request: Request,
    org_id: str,
    config_service: ConfigurationService,
    search: str | None,
    page: int,
    limit: int,
    include_registry: bool,
    fetch_auth_for_instance: Callable[[str], Awaitable[dict[str, Any] | None]],
    auth_status: str | None = None,
    include_has_credentials: bool = False,
    include_auth_key_for_registry: bool = False,
    expose_non_oauth_auth: bool = False,
    mask_non_oauth_auth: bool = False,
    toolset_type_filter: str | None = None,
    personal_owner_id: str | None = None,
) -> dict[str, Any]:
    """Build merged toolset list response for user- and agent-scoped endpoints. With
    `personal_owner_id`, that user's own personal instances are listed with the org's."""
    instances = await _load_toolset_instances(org_id, config_service)
    if personal_owner_id:
        instances = [*instances, *await toolset_store.load_user_instances(config_service, org_id, personal_owner_id)]
    registry = _get_registry(request)

    if toolset_type_filter and str(toolset_type_filter).strip():
        tt_filter = str(toolset_type_filter).strip().lower()
        instances = [
            i for i in instances
            if str(i.get("toolsetType", "")).strip().lower() == tt_filter
        ]

    search_lower = search.lower().strip() if search else None
    if search_lower:
        def _instance_matches_search(inst: dict[str, Any]) -> bool:
            name = (inst.get("instanceName") or "").lower()
            tt = (inst.get("toolsetType") or "").lower()
            if search_lower in name or search_lower in tt:
                return True
            meta = registry.get_toolset_metadata(tt) if tt else None
            if not meta:
                return False
            dn = (meta.get("display_name") or meta.get("displayName") or "").lower()
            desc = (meta.get("description") or "").lower()
            return search_lower in dn or search_lower in desc

        instances = [i for i in instances if _instance_matches_search(i)]

    if not instances and not include_registry:
        return _empty_toolsets_response(page, limit)

    async def _fetch_instance_with_auth(inst: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
        instance_id = inst.get("_id", "")
        try:
            auth = await fetch_auth_for_instance(instance_id)
            return inst, auth
        except Exception:
            return inst, None

    results = await asyncio.gather(*[_fetch_instance_with_auth(i) for i in instances])

    toolsets = []
    for inst, auth_record in results:
        toolset_type = inst.get("toolsetType", "")
        meta = registry.get_toolset_metadata(toolset_type)
        auth_type = str(inst.get("authType") or "").strip()
        auth_type_upper = auth_type.upper()
        is_authenticated = (
            auth_type_upper == "NONE"
            or bool(auth_record and auth_record.get("isAuthenticated", False))
        )

        meta_cfg = (meta.get("config") or {}) if meta else {}
        doc_links = meta_cfg.get("documentationLinks", []) if isinstance(meta_cfg, dict) else []
        if not isinstance(doc_links, list):
            doc_links = []

        toolset_entry: dict[str, Any] = {
            "instanceId": inst.get("_id"),
            "instanceName": inst.get("instanceName"),
            "toolsetType": toolset_type,
            "authType": auth_type,
            "oauthConfigId": inst.get("oauthConfigId"),
            "displayName": meta.get("display_name", toolset_type) if meta else toolset_type,
            "description": meta.get("description", "") if meta else "",
            "iconPath": meta.get("icon_path", "") if meta else "",
            "category": meta.get("category", "app") if meta else "app",
            "supportedAuthTypes": meta.get("supported_auth_types", []) if meta else [],
            "documentationLinks": doc_links,
            "toolCount": len(meta.get("tools", [])) if meta else 0,
            "tools": [_tool_row(toolset_type, t) for t in (meta.get("tools", []) if meta else [])],
            "isConfigured": True,
            "isAuthenticated": is_authenticated,
            # WP-64: why a sign-in is no longer there and since when (the harness withdrew one its vendor rejected),
            # so the person reads why to reconnect; never the credential itself.
            **(
                {"deauthReason": auth_record["deauthReason"], "deauthAt": auth_record.get("deauthAt")}
                if not is_authenticated and isinstance(auth_record, dict) and isinstance(auth_record.get("deauthReason"), str)
                else {}
            ),
            "isFromRegistry": False,
            "scope": toolset_store.instance_scope(inst),
            "createdBy": inst.get("createdBy"),
            "createdAtTimestamp": inst.get("createdAtTimestamp"),
            "updatedAtTimestamp": inst.get("updatedAtTimestamp"),
        }

        if include_has_credentials:
            toolset_entry["hasCredentials"] = (
                auth_type_upper != "OAUTH"
                and auth_record is not None
                and bool(auth_record.get("auth"))
            )

        # Non-OAuth: expose stored credential fields for list UIs (same as GET /my-toolsets).
        # Do NOT add a second branch that forces auth=null for real instances when
        # expose_non_oauth_auth is False — that caused isAuthenticated/hasCredentials to
        # reflect etcd while auth was always null (agent toolset dialog could not hydrate).
        if expose_non_oauth_auth:
            toolset_entry["auth"] = (
                auth_record.get("auth", None)
                if auth_type_upper != "OAUTH" and auth_record is not None
                else None
            )
            # The editor form sends the placeholder back to keep a masked value.
            if mask_non_oauth_auth and isinstance(toolset_entry["auth"], dict):
                toolset_entry["auth"] = _mask_agent_auth(toolset_entry["auth"], meta, auth_type)

        toolsets.append(toolset_entry)

    if include_registry:
        existing_types = {t.get("toolsetType", "").lower() for t in toolsets}
        registry_scope = (
            str(toolset_type_filter).strip().lower()
            if toolset_type_filter and str(toolset_type_filter).strip()
            else None
        )

        for toolset_name in registry.list_toolsets():
            meta = registry.get_toolset_metadata(toolset_name)
            if not meta or meta.get("isInternal", False):
                continue

            toolset_type = (meta.get("name") or toolset_name or "").lower()
            if registry_scope is not None and toolset_type != registry_scope:
                continue
            if not toolset_type or toolset_type in existing_types:
                continue

            if search_lower:
                display_name = meta.get("display_name", toolset_type)
                desc = (meta.get("description") or "")
                if (
                    search_lower not in display_name.lower()
                    and search_lower not in toolset_type.lower()
                    and search_lower not in desc.lower()
                ):
                    continue

            supported_auth_types = meta.get("supported_auth_types", [])
            auth_type_value = supported_auth_types[0] if supported_auth_types else "NONE"
            raw_tools = meta.get("tools", [])
            syn_cfg = meta.get("config") or {}
            syn_doc_links = syn_cfg.get("documentationLinks", []) if isinstance(syn_cfg, dict) else []
            if not isinstance(syn_doc_links, list):
                syn_doc_links = []

            synthetic_entry: dict[str, Any] = {
                "instanceId": "",
                "instanceName": f"{meta.get('display_name', toolset_type)}",
                "toolsetType": toolset_type,
                "authType": auth_type_value,
                "oauthConfigId": None,
                "displayName": meta.get("display_name", toolset_type),
                "description": meta.get("description", ""),
                "iconPath": meta.get("icon_path", ""),
                "category": meta.get("category", "app"),
                "supportedAuthTypes": supported_auth_types,
                "documentationLinks": syn_doc_links,
                "toolCount": len(raw_tools),
                "tools": [_tool_row(toolset_type, t) for t in raw_tools],
                "isConfigured": False,
                "isAuthenticated": False,
                "isFromRegistry": True,
            }
            if include_has_credentials:
                synthetic_entry["hasCredentials"] = False
            if include_auth_key_for_registry:
                synthetic_entry["auth"] = None
            toolsets.append(synthetic_entry)

    filter_counts = {
        "all": len(toolsets),
        "authenticated": sum(1 for t in toolsets if t.get("isAuthenticated")),
        "notAuthenticated": sum(1 for t in toolsets if not t.get("isAuthenticated")),
    }

    if auth_status == "authenticated":
        toolsets = [t for t in toolsets if t.get("isAuthenticated")]
    elif auth_status == "not-authenticated":
        toolsets = [t for t in toolsets if not t.get("isAuthenticated")]

    total = len(toolsets)
    start = (page - 1) * limit
    end = start + limit
    page_items = toolsets[start:end]

    # The agent builder offers a second instance of a type only when saving keeps it (P2.2).
    return {
        "status": "success",
        "instanceToolIds": instance_tool_ids_enabled(),
        "toolsets": page_items,
        "pagination": {
            "page": page,
            "limit": limit,
            "total": total,
            "totalPages": (total + limit - 1) // limit,
            "hasNext": end < total,
            "hasPrev": page > 1,
        },
        "filterCounts": filter_counts,
    }


async def _resolve_agent_with_permission(
    agent_key: str,
    request: Request,
) -> dict:
    """
    Verify the caller has any access to the agent and return the full agent
    document merged with their permission flags (including ``can_edit``). Does NOT
    enforce edit rights or service-account restrictions — use
    ``_require_agent_edit_access`` for write endpoints that need those checks.
    """
    user_context = _get_user_context(request)
    user_id = user_context["user_id"]
    org_id = user_context["org_id"]

    graph_provider = _get_graph_provider(request)
    try:
        user = await get_user_or_503(graph_provider, user_id)
        if not user:
            raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="User not found.")
        user_doc_key = user.get("_key") or user.get("id")
        if not user_doc_key:
            logger.error("toolsets.agent_permission.user_malformed user_id=%s", user_id)
            raise HTTPException(
                status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail=action_failed("check your access to this agent"),
            )

        # check_agent_permission(agent_id, user_id, org_id) — correct positional order
        perm = await check_agent_permission_or_503(graph_provider, agent_key, user_doc_key, org_id)
        if not perm:
            raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="Agent not found.")

        # get_agent(agent_id, org_id) — do NOT pass user_doc_key as org_id or org_id as transaction
        agent = await get_agent_or_503(graph_provider, agent_key, org_id)
        if not agent:
            raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="Agent not found.")

        agent.update(perm)
        return agent
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail="Failed to verify agent permissions.") from e


async def _require_agent_edit_access(
    agent_key: str,
    request: Request,
    feature_name: str = "toolsets",
    settings_path: str = "Your actions",
) -> dict:
    """
    Verify the caller has edit access to a service-account agent.
    Used by write endpoints (credential configure / OAuth) that require both
    ``can_edit`` rights and ``isServiceAccount`` on the agent.
    Returns the full agent document on success.

    ``feature_name``/``settings_path`` only affect the error text — reused as-is
    by ``app.api.routes.mcp_servers`` for MCP server agent-key credentials, which
    need the identical ``can_edit`` + ``isServiceAccount`` guard.
    """
    agent = await _resolve_agent_with_permission(agent_key, request)

    if not agent.get("can_edit", False):
        raise HTTPException(
            status_code=HttpStatusCode.FORBIDDEN.value,
            detail=f"You do not have permission to manage {feature_name} for this agent.",
        )

    # Per-agent credentials only apply to service account agents.
    # Regular agents use each person's own credentials, set under Your actions.
    if not agent.get("isServiceAccount", False):
        raise HTTPException(
            status_code=HttpStatusCode.BAD_REQUEST.value,
            detail=f"Per-agent {feature_name} credentials only apply to service account agents. "
                   f"For regular agents, configure credentials in {settings_path}.",
        )
    # Everyone who uses the agent acts with these credentials, so no single editor may choose them. A role that
    # cannot be read raises (503): an outage never lets the change through.
    if agent_credentials_admin_only() and not await credential_setter_is_admin(request):
        raise HTTPException(
            status_code=HttpStatusCode.FORBIDDEN.value,
            detail=f"Only an organization admin can manage {feature_name} credentials for a service account agent.",
        )
    return agent


_SETTER_IS_ADMIN = "agent_credential_setter_is_admin"


async def credential_setter_is_admin(
    request: Request, check: Callable[[str, Request, ConfigurationService], Awaitable[bool]] | None = None,
) -> bool:
    """Whether the caller saving a service account agent's credential administers the org: the live role, read
    once per request. Stored on the credential as ``setByAdmin``, so a record says who set it, not which build
    saved it. A role that cannot be read raises (``check_user_is_admin``). ``check`` is the calling route
    module's own admin check."""
    known = getattr(request.state, _SETTER_IS_ADMIN, None)
    if isinstance(known, bool):
        return known
    config_service = getattr(request.app.state, "config_service", None)
    if config_service is None:
        return False
    is_admin = bool(await (check or _check_user_is_admin)(_get_user_context(request)["user_id"], request, config_service))
    setattr(request.state, _SETTER_IS_ADMIN, is_admin)
    return is_admin


async def retire_tool_confirmation(
    config_service: ConfigurationService, agent_key: str, *, by_admin: bool, failure: str | None = None, saved: bool = False,
) -> None:
    """A service account agent's toolset credential is about to change: unless an org admin sets the new one,
    its tool confirmation goes, since the admin confirmed what the old account could list. Removing a credential
    always retires it. Run before the change, so a mark that cannot be dropped (503; a fault of ours is a 500 with
    ``failure``) leaves the credential as it was. A route that sets a credential runs it again once the credential is written, so a confirmation recorded
    between the two does not leave the agent off the admin's waiting list. Neither run is what keeps such a
    confirmation from covering the new account: the record's new ``credentialVersion`` does, which the gate checks
    against the record the run uses."""
    if by_admin:
        return
    try:
        await agent_tool_confirmation.forget(config_service, current_org_id(), agent_key)
    except Exception as e:
        if not saved:
            raise_if_unavailable(e)
        # The run after the write answers a plain 503: a Retry-After would invite sending the saved credential again,
        # over whatever another editor has set since.
        status = (
            HttpStatusCode.SERVICE_UNAVAILABLE if saved or isinstance(e, ConfigKeyNotDeletedError)     # the store kept it
            else HttpStatusCode.INTERNAL_SERVER_ERROR
        )
        raise HTTPException(
            status_code=status.value, detail=failure or action_failed("change this agent's credentials"),
        ) from e


async def retire_stale_tool_confirmation(
    config_service: ConfigurationService, agent_key: str, instance_id: str, version: str, *, by_admin: bool,
) -> None:
    """The second retirement, once a sign-in's credential is written: drops a confirmation recorded since the first
    one unless it already covers this credential version, so an admin's confirmation of the new account survives.
    The credential is stored by then and the gate checks its version, so a failure here is logged, not answered as a
    failed sign-in."""
    if by_admin:
        return
    org_id = current_org_id()
    try:
        await agent_tool_confirmation.forget_unless_it_admits(
            config_service, org_id, agent_key, instance_id, agent_tool_confirmation.CredentialAccount(version, False),
        )
    except Exception as e:
        error_class.log_failure(
            logger, "toolset.route.failed", e, op="retire_tool_confirmation", agent_key=agent_key,
            include_error_text=False,
        )


@router.get("/agents/{agent_key}", dependencies=[Depends(require_scopes(OAuthScopes.AGENT_READ))])
@inject
async def get_agent_toolsets(
    agent_key: str,
    request: Request,
    search: str | None = Query(None),
    page: int = Query(1, ge=1, description="Page number"),
    limit: int = Query(20, ge=1, le=200, description="Items per page"),
    *,
    include_registry: bool = Query(False, alias="includeRegistry"),
    toolset_type: str | None = Query(
        None,
        alias="toolsetType",
        description="When set, only instances for this toolset type (case-insensitive).",
    ),
    config_service: ConfigurationService = Depends(Provide[ConnectorAppContainer.config_service])
) -> dict[str, Any]:
    """
    Get all admin-created toolset instances merged with the agent's authentication status.
    Accessible to any user with view access to the agent (regular or service-account).

    When ``includeRegistry=true`` all toolsets known to the registry are included —
    non-configured ones appear with ``isConfigured: false`` and ``isAuthenticated: false``
    so the UI can display them as available options.

    Response shape mirrors GET /my-toolsets: includes pagination and filterCounts.

    Non-OAuth ``auth`` fields are included only when the caller has edit access
    (``can_edit`` on the agent). View-only users still see ``isAuthenticated`` /
    ``hasCredentials`` but not raw credential fields.
    """
    agent = await _resolve_agent_with_permission(agent_key, request)

    user_context = _get_user_context(request)
    org_id = user_context["org_id"]

    expose_non_oauth_auth_fields = bool(agent.get("can_edit", False))

    async def _fetch_agent_auth(instance_id: str) -> dict[str, Any] | None:
        return await config_service.get_config(_get_agent_auth_path(instance_id, agent_key), default=None)

    return await _build_toolsets_list_response(
        request=request,
        org_id=org_id,
        config_service=config_service,
        search=search,
        page=page,
        limit=limit,
        include_registry=include_registry,
        fetch_auth_for_instance=_fetch_agent_auth,
        include_has_credentials=True,
        include_auth_key_for_registry=True,
        expose_non_oauth_auth=expose_non_oauth_auth_fields,
        mask_non_oauth_auth=True,
        toolset_type_filter=toolset_type,
    )


def _tool_row(toolset_type: str, tool: dict[str, Any]) -> dict[str, Any]:
    """A tool as the toolset lists show it. Its tags go with it: the agent builder reads the ``people`` class
    from them to leave listing tools out when a whole toolset is dropped on a service account agent."""
    tags: list[dict[str, str]] = []
    for tag in tool.get("tags") or []:
        key = tag.get("key") if isinstance(tag, dict) else getattr(tag, "key", None)
        value = tag.get("value") if isinstance(tag, dict) else getattr(tag, "value", None)
        if isinstance(key, str) and isinstance(value, str):
            tags.append({"key": key, "value": value})
    return {
        "name": tool.get("name", ""),
        "fullName": f"{toolset_type}.{tool.get('name', '')}",
        "description": tool.get("description", ""),
        "tags": tags,
    }


# Bounds the per-agent reads of the admin's waiting list, so a large org does not flood the stores.
_CONFIRMATION_CHECKS_AT_ONCE = 8


def _agent_tool_confirmation_answer(
    agent: dict[str, Any], confirmation: dict[str, Any] | None, *, credentials_covered: bool = True,
) -> dict[str, Any]:
    service_agent = bool(agent.get("isServiceAccount", False))
    return {
        "serviceAccount": service_agent,
        # Only a service agent's tools run with a shared credential; any other agent has nothing to confirm.
        # A confirmation covers the tools selected when it was given, with the credentials held then; a tool this
        # agent added since, or a credential someone who is not an admin set since, is unconfirmed.
        "confirmed": (not service_agent) or (
            credentials_covered and agent_tool_confirmation.covers(confirmation, agent.get("toolsets"))
        ),
        "confirmedAt": (confirmation or {}).get("confirmedAt"),
        "adminOnly": agent_credentials_admin_only(),
    }


@router.get("/agents/{agent_key}/tool-confirmation", dependencies=[Depends(require_scopes(OAuthScopes.AGENT_READ))])
async def get_agent_tool_confirmation(agent_key: str, request: Request) -> dict[str, Any]:
    """Whether an org admin has confirmed a service account agent's tools. Until then its tools that list
    people, members, groups, sharees, roles or access requests are held. A failed read is a 503."""
    agent = await _resolve_agent_with_permission(agent_key, request)
    config_service = request.app.state.config_service
    try:
        confirmation = (
            await agent_tool_confirmation.read_confirmation(config_service, current_org_id(), agent_key)
            if agent.get("isServiceAccount") else None
        )
        credentials_covered = confirmation is None or await agent_tool_confirmation.covers_stored_credentials(
            config_service, current_org_id(), agent_key, confirmation, agent.get("toolsets"),
        )
    except Exception as e:
        raise HTTPException(
            status_code=HttpStatusCode.SERVICE_UNAVAILABLE.value, detail=action_failed("read this agent's confirmation"),
        ) from e
    return _agent_tool_confirmation_answer(agent, confirmation, credentials_covered=credentials_covered)


@router.post("/agents/{agent_key}/tool-confirmation", dependencies=[Depends(require_scopes(OAuthScopes.AGENT_WRITE))])
async def confirm_agent_tools(agent_key: str, request: Request) -> dict[str, Any]:
    """An org admin confirms a service account agent's tools: its tools that list people run from then on with
    the agent's credentials, for everyone who uses it. The caller's live role decides; a role that cannot be read
    is a 503, never a confirmation."""
    agent = await _resolve_agent_with_permission(agent_key, request)
    if not agent.get("isServiceAccount", False):
        raise HTTPException(
            status_code=HttpStatusCode.BAD_REQUEST.value,
            detail="Only a service account agent's tools need an admin's confirmation.",
        )
    if not await credential_setter_is_admin(request):
        raise HTTPException(
            status_code=HttpStatusCode.FORBIDDEN.value,
            detail="Only an organization admin can confirm a service account agent's tools.",
        )
    user_context = _get_user_context(request)
    try:
        confirmation = await agent_tool_confirmation.confirm(
            request.app.state.config_service, current_org_id(), agent_key, user_context["user_id"],
            toolsets=agent.get("toolsets"), reason="confirm",
        )
    except Exception as e:
        raise HTTPException(
            status_code=HttpStatusCode.SERVICE_UNAVAILABLE.value, detail=action_failed("confirm this agent's tools"),
        ) from e
    return _agent_tool_confirmation_answer(agent, confirmation)


@router.get("/agents-awaiting-confirmation", dependencies=[Depends(require_scopes(OAuthScopes.AGENT_READ))])
async def list_agents_awaiting_confirmation(request: Request) -> dict[str, Any]:
    """For an org admin: the service account agents whose tools no admin has confirmed yet."""
    if not await credential_setter_is_admin(request):
        raise HTTPException(
            status_code=HttpStatusCode.FORBIDDEN.value,
            detail="Only an organization admin can list the agents waiting for confirmation.",
        )
    user_context = _get_user_context(request)
    org_id = current_org_id()
    graph_provider = _get_graph_provider(request)
    try:
        user = await get_user_or_503(graph_provider, user_context["user_id"])
        user_key = (user or {}).get("_key") or (user or {}).get("id")
        if not user_key:
            raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="User not found.")
        agents = await graph_provider.get_all_agents(user_key, org_id, raise_on_error=True)
        rows = agents.get("agents", []) if isinstance(agents, dict) else agents or []
        service_agents = {
            key: agent for agent in rows
            if isinstance(agent, dict) and agent.get("isServiceAccount")
            and (key := str(agent.get("_key") or agent.get("id") or ""))
        }
        config_service = request.app.state.config_service
        with_confirmation = await agent_tool_confirmation.confirmed_agent_keys(config_service, org_id)
        limit = asyncio.Semaphore(_CONFIRMATION_CHECKS_AT_ONCE)

        async def covered(key: str) -> bool:
            # A confirmation covers the tools selected when it was given: one that predates a tool added since
            # (an editor's change, or an admin's change whose confirmation was not saved) leaves the agent waiting.
            async with limit:
                confirmation = await agent_tool_confirmation.read_confirmation(config_service, org_id, key)
                if confirmation is None:
                    return False
                agent = await get_agent_or_503(graph_provider, key, org_id)
                if agent is None:
                    return True
                # And the credentials held then: one someone who is not an admin set since leaves it waiting, as the
                # gate holds its listing tools.
                return agent_tool_confirmation.covers(
                    confirmation, agent.get("toolsets"),
                ) and await agent_tool_confirmation.covers_stored_credentials(
                    config_service, org_id, key, confirmation, agent.get("toolsets"),
                )

        checked = [key for key in service_agents if key in with_confirmation]
        done = {key for key, ok in zip(checked, await asyncio.gather(*(covered(k) for k in checked))) if ok}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=HttpStatusCode.SERVICE_UNAVAILABLE.value, detail=action_failed("list the agents waiting"),
        ) from e
    waiting = [
        {"agentKey": key, "name": agent.get("name") or ""}
        for key, agent in service_agents.items() if key not in done
    ]
    return {"agents": waiting}


@router.post("/agents/{agent_key}/instances/{instance_id}/authenticate", dependencies=[Depends(require_scopes(OAuthScopes.AGENT_WRITE))])
@inject
async def authenticate_agent_toolset(
    agent_key: str,
    instance_id: str,
    request: Request,
    config_service: ConfigurationService = Depends(Provide[ConnectorAppContainer.config_service])
) -> dict[str, Any]:
    """
    Save agent credentials for a toolset instance (API key / Basic auth).
    Only accessible to users with edit access to the agent.
    """
    await _require_agent_edit_access(agent_key, request)
    user_context = _get_user_context(request)
    org_id = user_context["org_id"]

    instances = await _load_toolset_instances(org_id, config_service)
    instance = next((i for i in instances if i.get("_id") == instance_id and i.get("orgId") == org_id), None)
    if not instance:
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail=not_found("This toolset"))

    auth_type = instance.get("authType", "")
    if auth_type.upper() == "OAUTH":
        raise HTTPException(
            status_code=HttpStatusCode.BAD_REQUEST.value,
            detail=f"For OAuth toolsets, use the /agents/{agent_key}/instances/{instance_id}/oauth/authorize endpoint."
        )

    body_data = await request.body()
    body = _parse_request_json(body_data)
    auth = body.get("auth", {})

    if not auth:
        raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail="Credentials are required.")
    _refuse_undeclared_auth_fields(request, instance, auth)
    if any(is_redacted_placeholder(v) for v in auth.values()):
        raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail="A masked value cannot be saved. Enter the value again.")
    _refuse_unusable_settings(instance.get("toolsetType", ""), instance.get("authType", ""), auth)

    # Validate required fields per auth type — mirrors the user authenticate endpoint
    if auth_type.upper() == "API_TOKEN":
        if not _credential_text(auth.get("apiToken")):
            raise InvalidAuthConfigError("apiToken is required for API_TOKEN auth type")
    elif auth_type.upper() == "BASIC_AUTH" and (
        not _credential_text(auth.get("username")) or not _credential_text(auth.get("password"))
    ):
        raise InvalidAuthConfigError("username and password are required for BASIC_AUTH auth type")

    setter_is_admin = await credential_setter_is_admin(request)
    await retire_tool_confirmation(config_service, agent_key, by_admin=setter_is_admin)
    now = get_epoch_timestamp_in_ms()
    agent_auth = {
        "isAuthenticated": True,
        "authType": auth_type,
        "instanceId": instance_id,
        "toolsetType": instance.get("toolsetType"),
        "auth": auth,
        "credentials": {},
        "updatedAt": now,
        "agentKey": agent_key,
        "setByAdmin": setter_is_admin,
        agent_tool_confirmation.CREDENTIAL_VERSION: agent_tool_confirmation.new_credential_version(),
    }

    try:
        await _save_auth_record(config_service, org_id, instance_id, agent_key, agent_auth, user_id=user_context["user_id"])
    except (SecretUnavailable, ConfigConflict, ConfigStoreUnavailable):
        raise
    except Exception as e:
        raise HTTPException(status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail="Failed to save agent credentials.") from e
    await retire_tool_confirmation(config_service, agent_key, by_admin=setter_is_admin, saved=True)

    return {"status": "success", "message": "Agent toolset authenticated successfully.", "isAuthenticated": True}


@router.put("/agents/{agent_key}/instances/{instance_id}/credentials", dependencies=[Depends(require_scopes(OAuthScopes.AGENT_WRITE))])
@inject
async def update_agent_toolset_credentials(
    agent_key: str,
    instance_id: str,
    request: Request,
    config_service: ConfigurationService = Depends(Provide[ConnectorAppContainer.config_service])
) -> dict[str, Any]:
    """Update agent credentials for a toolset instance."""
    await _require_agent_edit_access(agent_key, request)

    body_data = await request.body()
    body = _parse_request_json(body_data)
    auth = body.get("auth", {})

    if not auth:
        raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail="Credentials are required.")
    instance = await _instance_for_credential_update(
        instance_id, _get_user_context(request)["org_id"], config_service
    )
    _refuse_undeclared_auth_fields(request, instance, auth)
    _refuse_unusable_settings(instance.get("toolsetType", ""), instance.get("authType", ""), auth)

    org_id = current_org_id()
    records = legacy_records(config_service)
    setter_is_admin = await credential_setter_is_admin(request)
    await retire_tool_confirmation(config_service, agent_key, by_admin=setter_is_admin)

    def apply(existing_auth: Any) -> Any:  # noqa: ANN401
        if not existing_auth or not isinstance(existing_auth, dict):
            raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="No existing credentials found for this instance. Please authenticate first.")
        # GET /agents/{agent_key}/toolsets lists the saved values masked, and the edit form sends the mask back.
        new_auth = auth
        if any(is_redacted_placeholder(v) for v in auth.values()):
            new_auth = _keep_stored_secrets(
                auth,
                existing_auth.get("auth"),
                _declared_destination_fields(request, instance.get("toolsetType", ""), instance.get("authType", "")),
                _declared_field_defaults(request, instance.get("toolsetType", ""), instance.get("authType", "")),
            )
        # agentKey tracks which agent these creds belong to
        return {
            **existing_auth, "auth": new_auth, "updatedAt": get_epoch_timestamp_in_ms(), "agentKey": agent_key,
            "setByAdmin": setter_is_admin,
            agent_tool_confirmation.CREDENTIAL_VERSION: agent_tool_confirmation.new_credential_version(),
        }

    try:
        await records.update(
            "toolset", org_id, instance_id, agent_key, apply, user_id=_get_user_context(request)["user_id"]
        )
    except (HTTPException, SecretUnavailable, ConfigConflict):
        raise
    except Exception as e:
        raise HTTPException(status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail="Failed to update agent credentials.") from e
    await retire_tool_confirmation(config_service, agent_key, by_admin=setter_is_admin, saved=True)

    return {"status": "success", "message": "Agent credentials updated successfully."}


@router.delete("/agents/{agent_key}/instances/{instance_id}/credentials", dependencies=[Depends(require_scopes(OAuthScopes.AGENT_WRITE))])
@inject
async def remove_agent_toolset_credentials(
    agent_key: str,
    instance_id: str,
    request: Request,
    config_service: ConfigurationService = Depends(Provide[ConnectorAppContainer.config_service])
) -> dict[str, Any]:
    """Remove agent credentials for a toolset instance."""
    await _require_agent_edit_access(agent_key, request)

    auth_path = _get_agent_auth_path(instance_id, agent_key)

    try:
        from app.connectors.core.base.token_service.startup_service import (
            startup_service,
        )
        refresh_service = startup_service.get_toolset_token_refresh_service()
        if refresh_service:
            refresh_service.cancel_refresh_task(auth_path)
    except Exception as e:
        error_class.log_failure(logger, "toolset.route.failed", e, op="cancel_refresh")

    await retire_tool_confirmation(config_service, agent_key, by_admin=False, failure="Failed to remove agent credentials.")
    await _remove_credentials(
        config_service, instance_id, agent_key, _get_user_context(request)["user_id"], "Failed to remove agent credentials.",
    )

    return {"status": "success", "message": "Agent credentials removed successfully."}


@router.post("/agents/{agent_key}/instances/{instance_id}/reauthenticate", dependencies=[Depends(require_scopes(OAuthScopes.AGENT_WRITE))])
@inject
async def reauthenticate_agent_toolset(
    agent_key: str,
    instance_id: str,
    request: Request,
    config_service: ConfigurationService = Depends(Provide[ConnectorAppContainer.config_service])
) -> dict[str, Any]:
    """
    Clear the agent's OAuth tokens for an instance, requiring a new OAuth flow.
    """
    await _require_agent_edit_access(agent_key, request)
    user_context = _get_user_context(request)
    org_id = user_context["org_id"]

    instances = await _load_toolset_instances(org_id, config_service)
    instance = next((i for i in instances if i.get("_id") == instance_id and i.get("orgId") == org_id), None)
    if not instance:
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail=not_found("This toolset"))

    auth_path = _get_agent_auth_path(instance_id, agent_key)

    try:
        from app.connectors.core.base.token_service.startup_service import (
            startup_service,
        )
        refresh_service = startup_service.get_toolset_token_refresh_service()
        if refresh_service:
            refresh_service.cancel_refresh_task(auth_path)
    except Exception as e:
        error_class.log_failure(logger, "toolset.route.failed", e, op="cancel_refresh")

    await retire_tool_confirmation(config_service, agent_key, by_admin=False, failure="Failed to clear agent credentials.")
    await _remove_credentials(
        config_service, instance_id, agent_key, _get_user_context(request)["user_id"], "Failed to clear agent credentials.",
    )

    return {"status": "success", "message": "Agent credentials cleared. Please re-authenticate."}


@router.get("/agents/{agent_key}/instances/{instance_id}/oauth/authorize", dependencies=[Depends(require_scopes(OAuthScopes.AGENT_WRITE))])
@inject
async def get_agent_toolset_oauth_url(
    agent_key: str,
    instance_id: str,
    request: Request,
    base_url: str | None = Query(None),
    *,
    desktop: Annotated[bool, Query()] = False,
    config_service: ConfigurationService = Depends(Provide[ConnectorAppContainer.config_service])
) -> dict[str, Any]:
    """
    Get the OAuth authorization URL for an agent toolset instance.
    The OAuth state encodes agentKey instead of userId so the callback stores
    credentials under /services/toolsets/{instanceId}/{agentKey}.
    """
    await _require_agent_edit_access(agent_key, request)
    user_context = _get_user_context(request)
    org_id = user_context["org_id"]

    instances = await _load_toolset_instances(org_id, config_service)
    instance = next((i for i in instances if i.get("_id") == instance_id and i.get("orgId") == org_id), None)
    if not instance:
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail=not_found("This toolset"))

    auth_type = instance.get("authType", "")
    if auth_type != "OAUTH":
        raise OAuthConfigError(f"Instance '{instance_id}' uses {auth_type} authentication, not OAuth.")

    oauth_config_id = instance.get("oauthConfigId")
    toolset_type = instance.get("toolsetType", "")

    if not oauth_config_id:
        raise OAuthConfigError(
            f"Instance '{instance_id}' has no OAuth configuration linked. "
            "Please ask an administrator to update the instance with OAuth credentials."
        )

    oauth_cfg = await _resolve_oauth_config_for_flow(toolset_type, oauth_config_id, org_id, config_service, request)
    if not oauth_cfg:
        raise OAuthConfigError(f"OAuth configuration '{oauth_config_id}' not found for toolset '{toolset_type}'.")

    auth_config = {"type": "OAUTH", **oauth_cfg.get("config", {})}
    registry = _get_registry(request)
    base_url = await resolve_oauth_base_url(config_service, base_url)
    oauth_flow_config = await _build_oauth_config(auth_config, toolset_type, registry, base_url, request)

    # Use agentKey as the credential owner for agent-scoped OAuth
    agent_auth_path = _get_agent_auth_path(instance_id, agent_key)
    oauth_config_obj = get_oauth_config(oauth_flow_config)
    if not oauth_config_obj.scope and oauth_flow_config.get("scopes"):
        oauth_config_obj.scope = " ".join(oauth_flow_config["scopes"])

    oauth_provider = OAuthProvider(
        config=oauth_config_obj,
        configuration_service=config_service,
        credentials_path=agent_auth_path
    )

    try:
        auth_url = await oauth_provider.start_authorization()
        if not auth_url:
            raise OAuthConfigError("OAuth provider returned empty authorization URL")

        parsed_url = urlparse(auth_url)
        query_params = parse_qs(parsed_url.query)

        if "token_access_type" in query_params and query_params["token_access_type"] in [["None"], [None], ["null"], [""]]:
            del query_params["token_access_type"]

        original_state = query_params.get("state", [None])[0]
        if not original_state:
            raise OAuthConfigError("OAuth state parameter is missing from authorization URL")

        # Encode agentKey as the "user_id" in state and mark is_agent=True so
        # the callback can distinguish agent flows from regular user flows.
        encoded_state = mark_desktop_state(
            _encode_state_with_instance(original_state, instance_id, agent_key, is_agent=True), desktop=desktop
        )
        query_params["state"] = [encoded_state]

        final_url = f"{parsed_url.scheme}://{parsed_url.netloc}{parsed_url.path}?{urlencode(query_params, doseq=True)}"
        return {"success": True, "authorizationUrl": final_url, "state": encoded_state}
    except (OAuthConfigError, InvalidAuthConfigError):
        raise
    except Exception as e:
        raise HTTPException(status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail="Failed to generate OAuth authorization URL.") from e
    finally:
        await oauth_provider.close()
