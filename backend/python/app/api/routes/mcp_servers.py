"""MCP Servers API Routes — registry, org-scoped instances, auth, OAuth+DCR, and
live tool discovery for Model Context Protocol servers.

Architecture:
  - Catalog: in-memory templates (`app.agents.mcp.registry`), no secrets.
  - Admin creates "instances" (org-wide, no secrets): /services/mcp/instances/{instanceId}
  - Users authenticate against instances: POST /instances/{id}/authenticate (or OAuth)
  - Per-user/admin credentials: /services/mcp/credentials/{instanceId}/{userId}
  - GET /my-mcp-servers returns a merged view (instances + current user's auth status + tools)

Secrets are never written to plain dicts returned to the caller (OAuth client secrets and
admin-shared credentials are masked); the underlying `ConfigurationService` store encrypts
values at rest exactly like the toolsets/connectors credential paths.
"""
import asyncio
import copy
import logging
import unicodedata
import uuid
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal, NamedTuple, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.agents.agent_loop import tool_approvals
from app.agents.capability_sync import sync_capabilities
from app.agents.constants.mcp_server_constants import (
    SIGN_IN_STATE_TTL_SECONDS,
    get_mcp_credentials_path,
    get_mcp_dcr_client_path,
    get_mcp_oauth_client_config_path,
    get_mcp_oauth_state_claim_path,
    get_mcp_oauth_state_path,
    get_mcp_shared_dcr_client_path,
    get_mcp_unhashed_oauth_state_claim_path,
    get_mcp_unhashed_oauth_state_path,
)
from app.agents.credential_target import FINGERPRINT_FIELD
from app.agents.mcp import cimd, stdio_policy, step_up
from app.agents.mcp import dcr as dcr_module
from app.agents.mcp import lifecycle as mcp_lifecycle
from app.agents.mcp import logo as mcp_logo
from app.agents.mcp import oauth_client as oauth_client_module
from app.agents.mcp import service as mcp_service
from app.agents.mcp import token_refresh as mcp_token_refresh
from app.agents.mcp.client import MCPConnectionError, typed_refusal
from app.agents.mcp.discovery import (
    cached_tools_for_owner,
    credential_was_refused,
    discover_tools_for_owner,
)
from app.agents.mcp.errors import (
    MCPHttpStatusError,
    MCPInsufficientScopeError,
    MCPUrlBlockedError,
    insufficient_scope,
)
from app.agents.mcp.failure import (
    SIGN_IN_FAILURES,
    MCPFailureReason,
    classify_mcp_failure,
    log_discover_end,
    mcp_error_class,
    refused_address,
)
from app.agents.mcp.models import (
    DiscoveredOAuthMetadata,
    MCPAuthMode,
    MCPCategory,
    MCPServerInstanceConfig,
    MCPServerLogoPayload,
    MCPTransport,
    TokenEndpointAuthMethod,
    is_web_url,
)
from app.agents.mcp.naming import assign_namespaces
from app.agents.mcp.registry import MCPRegistry
from app.agents.mcp.runner_fields import DECLARED_EGRESS_HOSTS
from app.agents.mcp.service import mask_sent_credentials, template_connection_fields
from app.agents.mcp.url_guard import (
    MCPUrlPolicy,
    check_mcp_url_at_save,
    private_network_allowed,
)
from app.agents.mcp.www_authenticate import challenge_scopes
from app.api.middlewares.auth import (
    confirmed_role,
    refuse_delegated_caller,
    require_interactive_session,
    require_interactive_session_except,
    require_scopes,
)
from app.api.middlewares.caller_role import fetch_caller_role
from app.api.middlewares.request_log import (
    add_request_log_fields,
    bind_request_log_fields,
    mark_request_failure,
    path_log_fields,
)
from app.config.configuration_service import (
    NO_CHANGE,
    ConfigConflict,
    ConfigStoreUnavailable,
    ConfigurationService,
    delete_config_confirmed,
    delete_config_or_raise,
    update_config_changed,
)
from app.config.constants.http_status_code import HttpStatusCode
from app.config.constants.service import DefaultEndpoints, OAuthScopes
from app.config.replace_unreadable import current_grant
from app.core.org_context import current_org_id, org_of, spawn_in_request
from app.edition_config import (
    build_schedule_refresh_kwargs,
    can_reveal_secrets,
    forbid_inherited_mcp_mutation,
    get_mcp_instance_resolved,
    load_mcp_instances,
    mask_mcp_instance_for_response,
    resolve_instance_owner_config_service,
    resolve_mcp_instances_with_inheritance,
)
from app.harness.credentials.legacy_records import legacy_records
from app.harness.mcp_hub.settings import hub_enabled
from app.harness.mcp_runner.settings import runners_enabled
from app.utils import error_class
from app.utils.concurrency import gather_with_concurrency
from app.utils.desktop_state import (
    mark_desktop_state,
    strip_desktop_state,
)
from app.utils.encryption.encryption_service import SecretUnavailable
from app.utils.env_utils import env_int
from app.utils.oauth_errors import authorization_error_class, authorization_error_code
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from app.utils.user_lookup import await_or_503
from app.utils.user_messages import action_failed
from harness_core.mcp_hub.errors import MCPHubRefused
from harness_core.sandbox.egress.policy import normalize_host
from harness_core.sandbox.mcp_runner.errors import MCPRunnerRefused
from harness_core.sandbox.mcp_runner.policy import parse_egress_host

logger = logging.getLogger(__name__)
DEFAULT_ENDPOINTS_PATH = "/services/endpoints"
# How long a listing (`/my-mcp-servers`, `/agents/{key}` with tools) waits for any one server's
# tools. Pages — the builder, chat, projects — wait on the whole listing, so one slow server must
# not hold them; chat itself still gives each server its full discovery budget.
LISTING_DISCOVERY_BUDGET_SECONDS = 10.0
# A listing discovers at most this many servers at once: each one can be a new connection, a
# token refresh or a local process started.
LISTING_DISCOVERY_CONCURRENCY = 8
# And waits this long for all of them; a server whose turn comes too late is reported as timed
# out rather than holding the page.
LISTING_DISCOVERY_DEADLINE_SECONDS = 15.0
# With less time than this left before the deadline, a server isn't contacted at all: no
# connection or local process is started only to be cut off.
LISTING_DISCOVERY_MIN_SECONDS = 1.0


# ============================================================================
# Request bodies
# ============================================================================


_MAX_SECRET_CHARS = 16_384


def _single_line(value: Optional[str]) -> Optional[str]:
    if value is not None and ("\r" in value or "\n" in value):
        raise ValueError("must be a single line")
    return value


class AuthenticateRequest(BaseModel):
    """Non-OAuth credential payload — fields depend on the instance's authMode. Bounded, and a
    header value is one line, so it can't smuggle a second header."""

    model_config = ConfigDict(populate_by_name=True)

    api_token: Optional[str] = Field(default=None, alias="apiToken", max_length=_MAX_SECRET_CHARS)
    # Accepted for older clients but ignored: the instance decides which header carries the
    # credential, never the person entering it.
    header_name: Optional[str] = Field(default=None, alias="headerName", max_length=128)
    header_value: Optional[str] = Field(default=None, alias="headerValue", max_length=_MAX_SECRET_CHARS)
    # STDIO multi-env (allowlisted against instance requiredEnv/optionalEnv), e.g. Slack.
    env: Optional[dict[Annotated[str, Field(max_length=128)], Annotated[str, Field(max_length=_MAX_SECRET_CHARS)]]] = Field(
        default=None, max_length=64,
    )

    @field_validator("header_value")
    @classmethod
    def _header_value_is_one_line(cls, value: Optional[str]) -> Optional[str]:
        return _single_line(value)


class OAuthClientConfigRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    client_id: str = Field(alias="clientId")
    client_secret: str = Field(alias="clientSecret")


class OAuthDiscoveryRequest(BaseModel):
    """Body for `POST /oauth/discover` — probe a server URL for live OAuth metadata before
    an instance exists (needed by the config panel in create mode)."""

    url: str


# ============================================================================
# Helpers — user context, admin gate, registry, storage
# ============================================================================


def _get_user_context(request: Request) -> dict[str, Any]:
    """Extract and validate user context from request (same convention as toolsets)."""
    user = getattr(request.state, "user", {}) or {}
    user_id = user.get("userId")
    org_id = user.get("orgId")

    if not user_id or not org_id:
        raise HTTPException(
            status_code=HttpStatusCode.UNAUTHORIZED.value,
            detail="Authentication required. Please provide valid user credentials.",
        )

    return {"user_id": user_id, "org_id": org_id}


async def _check_user_is_admin(
    user_id: str,
    request: Request,
    config_service: ConfigurationService,
) -> bool:
    """Admin gate for MCP routes: the live role Node reports for the caller's own token,
    never a client- or proxy-supplied flag. ``user_id`` is kept for existing callers.
    No answer from Node is the sign-in 503."""
    del user_id
    return confirmed_role(await fetch_caller_role(request, config_service)).is_admin


def _get_config_service(request: Request) -> ConfigurationService:
    """Configuration service is set on `app.state` at connectors-service startup —
    no DI wiring needed for this module (same pattern as `_get_registry`/`_get_graph_provider`
    for the toolset registry / graph provider).
    """
    config_service = getattr(request.app.state, "config_service", None)
    if not config_service:
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail="Configuration service not initialized. Please contact system administrator.",
        )
    return config_service


async def _require_mcp_enabled(request: Request) -> None:
    """FastAPI dependency — rejects the request with 403 when the ``ENABLE_MCP``
    platform feature flag is disabled for the calling org, and 503 when the store
    could not answer the read.  Applied to every MCP
    endpoint so that visibility, auth, and runtime are gated consistently."""
    from app.agents.mcp.service import is_mcp_enabled

    try:
        enabled = await is_mcp_enabled(_get_config_service(request), on_unreadable="raise")
    except SecretUnavailable:
        # The platform settings cannot be read (a changed SECRET_KEY): the flag is unavailable, not off. Every MCP route
        # answers 503 so the page shows why, except an admin's explicit deletion of unreadable server records, which
        # needs no flag (it holds the recovery grant; the route checks it again) and must stay reachable.
        route = request.scope.get("route")
        if current_grant() is not None and getattr(route, "endpoint", None) is delete_unreadable_instances:
            return
        raise
    if not enabled:
        raise HTTPException(
            status_code=HttpStatusCode.FORBIDDEN.value,
            detail="MCP servers are disabled for this organization.",
        )


router = APIRouter(
    prefix="/api/v1/mcp-servers",
    tags=["mcp-servers"],
    dependencies=[
        Depends(_require_mcp_enabled), Depends(path_log_fields(instance_id="mcp_server_id", agent_key="agent_id")),
    ],
)

# Classes of a provider that is down or failing, as opposed to one refusing what we sent.
_UPSTREAM_CLASSES = frozenset({"unavailable", "timeout", "upstream_5xx"})


def _hand_over_mcp_failure(
    request: Request, e: BaseException, *, status: int, detail: str, reason: str, error_class: str | None = None,
    coded: bool = False,
) -> HTTPException:
    """The HTTPException to raise ``from e`` for an MCP server's or OAuth provider's failure, marked for the
    request's line with what only this route knows: the MCP class, the reason, and that the cause's text (the
    server's or provider's answer) stays off the line. `coded`: the body carries the reason as `reasonCode`,
    so a client can tell the server's failure from one of our own (an uncoded 5xx)."""
    http_exc = HTTPException(status_code=status, detail={"reasonCode": reason, "message": detail} if coded else detail)
    mark_request_failure(request, http_exc, error_class=error_class or mcp_error_class(e), reason=reason,
                         include_error_text=False)
    return http_exc


_ADDRESS_BLOCKED = (
    "This MCP server's address points to a private or internal network and is blocked. "
    "Ask an admin to change the server URL."
)
_SIGN_IN_ADDRESS_BLOCKED = (
    "This MCP server's sign-in address points to a private or internal network and is blocked. "
    "Ask an admin to change the server's OAuth settings."
)
_POLICY_REFUSED = "This server's settings aren't allowed on this deployment. Ask an admin to check them."


def _refused_by_policy(request: Request, e: BaseException, *, reason: str, sign_in: bool = False) -> HTTPException:
    """The HTTPException for a URL the guard refused or a launch the local-command policy refused
    (`MCPFailureReason.BLOCKED`): 403, not 502, because only an administrator can fix it and the
    gateway passes a 4xx's reason on. Never the refused address."""
    if refused_address(e):
        detail = _SIGN_IN_ADDRESS_BLOCKED if sign_in else _ADDRESS_BLOCKED
    else:
        detail = _POLICY_REFUSED
    return _hand_over_mcp_failure(request, e, status=HttpStatusCode.FORBIDDEN.value, detail=detail, reason=reason)


def _get_mcp_registry(request: Request) -> MCPRegistry:
    registry = getattr(request.app.state, "mcp_registry", None)
    if not registry:
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail="MCP registry not initialized. Please contact system administrator.",
        )
    return registry


async def _get_configured_frontend_base_url(config_service: ConfigurationService) -> str:
    """The configured public frontend address, or the default when none is configured. A store
    that can't be read is an error, not "none configured": the default address would make every
    registered OAuth client look registered for the wrong address and get replaced."""
    try:
        endpoints = await config_service.get_config(DEFAULT_ENDPOINTS_PATH, use_cache=False, raise_on_error=True)
    except Exception as e:
        raise HTTPException(
            status_code=HttpStatusCode.SERVICE_UNAVAILABLE.value,
            detail="The server's public address couldn't be read. Please try again in a moment.",
        ) from e
    frontend = endpoints.get("frontend") if isinstance(endpoints, dict) else None
    frontend_url = frontend.get("publicEndpoint") if isinstance(frontend, dict) else None
    if isinstance(frontend_url, str) and frontend_url.strip():
        return frontend_url.strip().rstrip("/")
    return DefaultEndpoints.FRONTEND_ENDPOINT.value.rstrip("/")


MCP_OAUTH_CALLBACK_PATH = "/mcp-servers/oauth/callback/"


async def _mcp_oauth_redirect_uri(config_service: ConfigurationService) -> str:
    """Where the provider sends the browser back: the configured public frontend address, its
    sub-path included. Never taken from the browser: registered as a shared client's redirect
    URI, a path chosen by whoever signed in first would hold for everyone."""
    return f"{await _get_configured_frontend_base_url(config_service)}{MCP_OAUTH_CALLBACK_PATH}"


async def _displayed_redirect_uri(config_service: ConfigurationService) -> Optional[str]:
    """The redirect URI for the admin form, or None when it can't be read right now (the form
    then shows its own stand-in); only sign-in has to fail on that."""
    try:
        return await _mcp_oauth_redirect_uri(config_service)
    except HTTPException:
        return None


# Treat a client secret as expired a little early, so a sign-in isn't started with one that
# lapses before the code is exchanged.
_DCR_SECRET_EXPIRY_MARGIN_SECONDS = 300


def _dcr_secret_expired(record: dict[str, Any]) -> bool:
    expires_at = record.get("clientSecretExpiresAt")
    if not isinstance(expires_at, int) or expires_at <= 0:
        return False
    return expires_at <= get_epoch_timestamp_in_ms() // 1000 + _DCR_SECRET_EXPIRY_MARGIN_SECONDS


def _dcr_client_fits(record: dict[str, Any], redirect_uri: str) -> bool:
    """A stored registration is still usable for `redirect_uri`. Records from before the
    redirect URI and expiry were kept can't be checked, and are trusted as before."""
    if record.get(mcp_token_refresh.REJECTED_AT_FIELD):
        return False
    registered_for = record.get("redirectUri")
    if registered_for and registered_for != redirect_uri:
        return False
    return not _dcr_secret_expired(record)


# ---------------------------------------------------------------------------
# Instance storage
# ---------------------------------------------------------------------------



_load_org_instances = load_mcp_instances


async def _get_org_instance(
    instance_id: str, config_service: ConfigurationService, org_id: str, user_id: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """The instance as the caller sees it, or None; a store that could not answer is a 503, not "not found"."""
    return await await_or_503(get_mcp_instance_resolved(instance_id, config_service, org_id, user_id, raise_on_error=True))


async def _visible_instances(
    config_service: ConfigurationService, org_id: str, user_id: Optional[str] = None,
) -> list[dict[str, Any]]:
    """The instances the caller sees; a store that cannot be read is 503 naming it, never an empty list (CPD-7 FB-3)."""
    try:
        return await resolve_mcp_instances_with_inheritance(config_service, org_id, user_id)
    except mcp_service.MCPInstancesUnavailable as exc:
        raise HTTPException(
            status_code=HttpStatusCode.SERVICE_UNAVAILABLE.value,
            detail={"reasonCode": exc.reason_code, "message": "MCP servers can't be reached right now. Try again later."},
        ) from exc


async def _require_org_instance(
    instance_id: str, config_service: ConfigurationService, user_context: dict[str, Any]
) -> dict[str, Any]:
    """The instance as the caller sees it; another org's answers 404 like a missing one."""
    instance = await _get_org_instance(instance_id, config_service, current_org_id(), user_context["user_id"])
    if not instance:
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="MCP server instance not found.")
    return instance

MAX_PERSONAL_INSTANCES_ENV = "MCP_MAX_PERSONAL_INSTANCES"
DEFAULT_MAX_PERSONAL_INSTANCES = 25


def _max_personal_instances() -> int:
    return env_int(MAX_PERSONAL_INSTANCES_ENV, DEFAULT_MAX_PERSONAL_INSTANCES, lo=0)


def _name_key(name: object) -> str:
    """How two names compare: case, runs of spaces and look-alike Unicode forms (full-width
    letters, ligatures) don't tell servers apart to a reader. The form mirrors this in
    `server-names.ts`."""
    return " ".join(unicodedata.normalize("NFKC", str(name or "")).split()).casefold()


async def _refuse_taken_name(
    config_service: ConfigurationService,
    name: str,
    *,
    scope: str,
    org_id: str,
    user_id: str,
    instance_id: Optional[str] = None,
) -> None:
    """People pick servers by name, so no two in one list share a name, whatever their type.

    A personal server is checked against what its owner sees (the org's servers and their own);
    an org server against the org's only, since administrators never see personal servers.
    shortcut: check-then-write, so two saves at the same instant can both pass; closing that
    needs a unique key in the store.
    """
    # Every record or none: a list missing the one that holds the name would let it through.
    try:
        if scope == mcp_service.SCOPE_PERSONAL:
            seen = await mcp_service.load_visible_instances(config_service, org_id, user_id, strict=True)
        else:
            seen = await mcp_service.load_org_instances(config_service, org_id, strict=True)
    except Exception as exc:
        logger.warning("Couldn't read the MCP servers to check a name", exc_info=True)
        raise HTTPException(
            status_code=HttpStatusCode.SERVICE_UNAVAILABLE.value,
            detail="Couldn't check whether another MCP server already has this name. Try again.",
        ) from exc
    key = _name_key(name)
    if key and any(i.get("_id") != instance_id and _name_key(i.get("name")) == key for i in seen):
        raise HTTPException(
            status_code=HttpStatusCode.CONFLICT.value,
            detail=f'An MCP server named "{" ".join(name.split())}" already exists. Choose another name.',
        )


async def _require_manage_access(
    instance: dict[str, Any],
    user_context: dict[str, Any],
    request: Request,
    config_service: ConfigurationService,
    action: str,
) -> None:
    """Org instances are managed by administrators, a personal instance by its owner only."""
    if mcp_service.is_personal(instance) and instance.get("createdBy") == user_context["user_id"]:
        return
    if not mcp_service.is_personal(instance) and await _check_user_is_admin(user_context["user_id"], request, config_service):
        return
    raise HTTPException(status_code=HttpStatusCode.FORBIDDEN.value, detail=f"Only administrators can {action} this MCP server.")


def _validate_personal_instance(payload: MCPServerInstanceConfig) -> None:
    """Any user can create a personal instance, so it gets none of the server-side reach an
    administrator's may have: no local process, no shared credential."""
    if payload.transport == MCPTransport.STDIO:
        raise _bad_request("Personal MCP servers can't run a local command (STDIO). Use a remote server URL instead.")
    if payload.use_admin_auth:
        raise _bad_request("Personal MCP servers can't share an administrator credential.")


def _bad_request(detail: str) -> HTTPException:
    return HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail=detail)


def _refuse_replaced_template(payload: MCPServerInstanceConfig, registry: MCPRegistry) -> None:
    """A replaced catalog entry makes no new servers; the ones already made from it keep running."""
    template = registry.get_template(payload.type_id) if payload.type_id else None
    if template is None or not template.replaced_by:
        return
    replacement = registry.get_template(template.replaced_by)
    instead = f" Add {replacement.display_name} instead." if replacement else ""
    raise _bad_request(f"{template.display_name} is no longer offered for new servers.{instead}")


def _bad_request(detail: str) -> HTTPException:
    return HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail=detail)


def _check_declared_egress(payload: MCPServerInstanceConfig) -> None:
    """The hosts a custom STDIO server's runner may reach, in the runner's own syntax; no other server declares any."""
    if not payload.egress_hosts:
        return
    if payload.type_id or payload.transport != MCPTransport.STDIO:
        raise _bad_request("Only a custom STDIO server lists the hosts it reaches.")
    try:
        hosts = [parse_egress_host(host) for host in payload.egress_hosts]
    except MCPRunnerRefused as e:
        raise _bad_request(str(e)) from e
    # The proxy goes by the first entry for a host and port, so two that differ would depend on their order.
    https: dict[tuple[str, tuple[int, ...]], bool] = {}
    for host in hosts:
        if https.setdefault((normalize_host(host.host), host.ports), host.https) != host.https:
            raise _bad_request(f"{host.host}:{host.ports[0]} is listed both with and without http://. List it once.")


def _validate_instance_config(payload: MCPServerInstanceConfig, registry: MCPRegistry) -> None:
    """Cross-field validation the Pydantic model alone can't express, plus the STDIO
    launch policy (`app.agents.mcp.stdio_policy`). Shared by create and update."""
    if payload.use_admin_auth and payload.auth_mode not in (MCPAuthMode.API_TOKEN, MCPAuthMode.HEADERS):
        raise _bad_request("A shared admin credential applies only to API token or header sign-in.")
    _check_declared_egress(payload)
    if payload.type_id:
        template = registry.get_template(payload.type_id)
        if not template:
            raise _bad_request(f"Unknown catalog type_id: {payload.type_id}")
        # Everything else about a catalog server comes from its template (see
        # `_build_instance_record`); a different transport would pair the catalog's name
        # with a command or URL the request chose.
        if payload.transport != template.transport:
            raise _bad_request(
                f"Catalog server '{template.type_id}' uses the {template.transport.value} transport; "
                "it cannot be changed."
            )
        if (payload.command and payload.command != template.command) or (
            payload.args and list(payload.args) != list(template.args)
        ):
            raise _bad_request(
                f"Catalog server '{template.type_id}' always runs its catalog command; "
                "command and args cannot be overridden. Add a custom server instead."
            )
        if template.supported_auth_modes and payload.auth_mode not in template.supported_auth_modes:
            raise _bad_request(f"{template.display_name} does not support the {payload.auth_mode.value} auth mode.")
        if template.url_editable is True and not (payload.url or "").strip():
            raise _bad_request(f"{template.display_name} needs your server URL.")
        return

    # Custom server — validate transport-specific required fields.
    if payload.transport == MCPTransport.STDIO:
        try:
            stdio_policy.check_env_names(payload.required_env)
        except stdio_policy.StdioPolicyError as e:
            raise _bad_request(str(e)) from e
        if not stdio_policy.custom_stdio_allowed():
            raise HTTPException(
                status_code=HttpStatusCode.FORBIDDEN.value,
                detail=stdio_policy.CUSTOM_STDIO_DISABLED_MESSAGE,
            )
        try:
            stdio_policy.check_stdio_command(payload.command, payload.args)
        except stdio_policy.StdioPolicyError as e:
            raise _bad_request(str(e)) from e
    elif not payload.url:
        raise _bad_request("A custom SSE/streamable_http MCP server requires a url.")


def _assert_instance_urls_allowed(record: dict[str, Any]) -> None:
    """The server URL and token URL are fetched server-side; `authorizationUrl` only ever
    opens in the user's browser, so it is not checked here."""
    allow_private = private_network_allowed(record)
    urls = [record.get("tokenUrl")]
    if record.get("transport") != MCPTransport.STDIO.value:
        urls.append(record.get("url"))
    for url in filter(None, urls):
        try:
            check_mcp_url_at_save(url, allow_private=allow_private)
        except MCPUrlBlockedError as e:
            raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail=str(e)) from e


def _build_instance_record(
    payload: MCPServerInstanceConfig,
    instance_id: str,
    org_id: str,
    user_id: str,
    registry: MCPRegistry,
    existing: Optional[dict[str, Any]] = None,
    *,
    scope: str = mcp_service.SCOPE_ORG,
) -> dict[str, Any]:
    """Merge a validated request body into the stored instance record (camelCase, no secrets)."""
    template = registry.get_template(payload.type_id) if payload.type_id else None
    now_ms = get_epoch_timestamp_in_ms()

    record: dict[str, Any] = {
        "_id": instance_id,
        "orgId": org_id,
        "createdBy": existing.get("createdBy") if existing else user_id,
        "name": payload.name,
        "typeId": payload.type_id,
        "transport": (template.transport if template else payload.transport).value,
        "authMode": payload.auth_mode.value,
        "useAdminAuth": payload.use_admin_auth,
        "description": payload.description,
        "headerName": payload.header_name,
        "isCustom": payload.type_id is None,
        "scope": scope,
        "connectTimeoutSeconds": payload.connect_timeout_seconds,
        "callTimeoutSeconds": payload.call_timeout_seconds,
        mcp_service.SHARED_CREDENTIAL_SLOT_MARKER: True,
        "createdAt": existing.get("createdAt") if existing else now_ms,
        "updatedAt": now_ms,
    }
    if template:
        # A catalog server's launch and OAuth settings are fixed by its template: taking
        # them from the request would let a "GitHub" instance run any command or URL.
        # `url_editable` is the exception: the admin supplies that one address.
        fields = template_connection_fields(template)
        if template.url_editable is True:
            fields["url"] = payload.url
        record.update(fields)
    else:
        record.update({
            "command": payload.command,
            "args": list(payload.args or []),
            "requiredEnv": list(payload.required_env or []),
            "optionalEnv": [],
            DECLARED_EGRESS_HOSTS: [h.strip() for h in payload.egress_hosts],
            "url": payload.url,
            "authorizationUrl": payload.authorization_url,
            "tokenUrl": payload.token_url,
            "scopes": list(payload.scopes or []),
        })
    # When the connection target last changed: a credential obtained before that is not for the target now.
    if existing is not None and mcp_service.connection_target(existing, registry) != mcp_service.connection_target(record, registry):
        record["targetChangedAt"] = now_ms
    elif existing is not None and existing.get("targetChangedAt") is not None:
        record["targetChangedAt"] = existing["targetChangedAt"]
    # Per-server settings an edition extension writes on its own routes (runner, boundary): an instance edit keeps
    # them, so no edit form can mark a server as inside the organization on the side.
    for kept in ("egressHosts", "runnerImage", "insideOrganization", "insideOrganizationSetBy", "insideOrganizationSetAt"):
        if existing and kept in existing:
            record[kept] = existing[kept]
    return record


# ---------------------------------------------------------------------------
# Effective auth resolution (shared by discovery + the agent-loop runtime) —
# implementations live in `app.agents.mcp.service` (see that module's docstring);
# aliased here under the original private names for route-internal call sites and
# existing tests.
# ---------------------------------------------------------------------------

_resolve_effective_user_auth = mcp_service.resolve_effective_user_auth
_instance_config_model_from_dict = mcp_service.instance_config_from_dict
_credentials_to_discovery_dict = mcp_service.credentials_to_discovery_dict




# ============================================================================
# Catalog
# ============================================================================


@router.get("/catalog", dependencies=[Depends(require_scopes(OAuthScopes.MCP_READ))])
async def list_catalog(
    request: Request,
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=50, ge=1, le=200),
    search: Optional[str] = Query(default=None, max_length=200),
    category: Optional[MCPCategory] = Query(default=None),
) -> dict[str, Any]:
    _get_user_context(request)
    registry = _get_mcp_registry(request)

    from app.agents.mcp.catalog import paginate, rank_templates

    matches = rank_templates(registry.list_templates(), search, category.value if category else None)
    page_items, total = paginate(matches, page, limit)

    return {
        # `matchedCapability` says which job a search matched, so the UI can show why.
        "templates": [
            {**m.template.model_dump(by_alias=True), **({"matchedCapability": m.capability} if m.capability else {})}
            for m in page_items
        ],
        "total": total,
        "page": page,
        "limit": limit,
        "customStdioAllowed": stdio_policy.custom_stdio_allowed(),
    }


@router.get("/popular", dependencies=[Depends(require_scopes(OAuthScopes.MCP_READ))])
async def list_popular_servers(request: Request, limit: int = Query(default=6, ge=1, le=50)) -> dict[str, Any]:
    """The organization's servers people signed in to, most used first: counts only, never who.

    Servers people reach through one shared credential, or with no sign-in, keep no per-person
    record, so they aren't ranked here.
    """
    user_context = _get_user_context(request)
    config_service = _get_config_service(request)
    # Only the servers this person can see: an edition may keep an admin server from some members.
    visible = await _visible_instances(config_service, current_org_id(), user_context["user_id"])
    rows = await mcp_service.popular_org_servers(config_service, visible)
    return {"servers": rows[:limit]}


@router.get("/catalog/{type_id}", dependencies=[Depends(require_scopes(OAuthScopes.MCP_READ))])
async def get_catalog_template(request: Request, type_id: str) -> dict[str, Any]:
    _get_user_context(request)
    registry = _get_mcp_registry(request)
    template = registry.get_template(type_id)
    if not template:
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="Unknown MCP server type.")
    return template.model_dump(by_alias=True)


# ============================================================================
# Instances (admin-managed)
# ============================================================================


@router.get("/instances", dependencies=[Depends(require_scopes(OAuthScopes.MCP_READ))])
async def list_instances(request: Request) -> dict[str, Any]:
    """The org's instances. Users' personal instances are their own and aren't listed here."""
    config_service = _get_config_service(request)
    user_context = _get_user_context(request)
    is_admin = await _check_user_is_admin(user_context["user_id"], request, config_service)
    if not is_admin:
        raise HTTPException(status_code=HttpStatusCode.FORBIDDEN.value, detail="Only administrators can list MCP server instances.")

    instances = await _visible_instances(config_service, current_org_id())

    async def _mark_oauth_client_config(instance: dict[str, Any]) -> None:
        instance["scope"] = mcp_service.instance_scope(instance)
        owner_svc = await resolve_instance_owner_config_service(instance["_id"], config_service) or config_service
        instance["hasOAuthClientConfig"] = bool(
            await owner_svc.get_config(get_mcp_oauth_client_config_path(instance["_id"]), default=None)
        )
        instance["disabledReason"] = stdio_policy.instance_disabled_reason(instance)

    await asyncio.gather(*[_mark_oauth_client_config(i) for i in instances])
    reveal = can_reveal_secrets(request)
    instances = [mask_mcp_instance_for_response(i, reveal=reveal) for i in instances]
    return {"instances": instances}


# What a member sees of an org server is enough to connect to it and use it; how to reach it
# stays with administrators, because a URL or argument can carry a credential.
_ADMIN_ONLY_CONNECTION_FIELDS = frozenset({"url", "command", "args", "authorizationUrl", "tokenUrl", "scopes", DECLARED_EGRESS_HOSTS})


def _without_connection_details(instance: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in instance.items() if k not in _ADMIN_ONLY_CONNECTION_FIELDS}


async def _save_record(
    config_service: ConfigurationService, path: str, record: dict[str, Any], *, edited_from: dict[str, Any] | None = None,
) -> bool:
    """Write one record through ``update_config``. An unreadable stored value or a lost race (HTTP 503 / 409) passes
    through; any other failure to save answers ``False`` so the route reports it in its own words. ``edited_from`` is the
    record an edit was built from: when the stored one is no longer exactly that (it was saved since, even within the
    same millisecond), the edit is refused with ``ConfigConflict`` (409) and nothing is written."""

    def save(current: Any) -> Any:  # noqa: ANN401
        if edited_from is not None and current != edited_from:
            raise ConfigConflict(path)
        return record

    try:
        return await config_service.update_config(path, save)
    except HTTPException:
        raise
    except Exception:
        logger.exception("Could not save %s", path)
        return False
def _refuse_delegated_stdio(request: Request, payload: MCPServerInstanceConfig) -> None:
    """A STDIO server runs a command on the PipesHub host; setting one up takes an
    interactive session, so a token cannot, whatever its scopes."""
    if payload.transport == MCPTransport.STDIO:
        refuse_delegated_caller(request)


# What a token may send when it adds a server. Everything else (``url``,
# ``authorizationUrl``, ``tokenUrl``, ``headerName``, the STDIO command fields, and any key added
# later) sets where credentials are sent or what runs, so it takes an interactive session; a
# catalog server takes those from its template. Allowed keys, and why each is safe:
#   name, description: labels.
#   typeId: which catalog server; its template fixes the URLs.
#   scope: whose server it is (the handler checks the caller may use it).
#   transport, authMode, useAdminAuth: how it connects and signs in; credentials are elsewhere.
#   scopes: the OAuth scopes asked of the server's own sign-in.
_MCP_INSTANCE_ALLOWED: dict[str, Any] = {
    "name": True, "description": True, "typeId": True, "scope": True,
    "transport": True, "authMode": True, "useAdminAuth": True, "scopes": True,
}


@router.post(
    "/instances",
    status_code=HttpStatusCode.CREATED.value,
    dependencies=[Depends(require_interactive_session_except(_MCP_INSTANCE_ALLOWED)), Depends(require_scopes(OAuthScopes.MCP_WRITE))],
)
async def create_instance(
    request: Request,
    payload: MCPServerInstanceConfig,
) -> dict[str, Any]:
    _refuse_delegated_stdio(request, payload)
    config_service = _get_config_service(request)
    user_context = _get_user_context(request)
    org_id = user_context["org_id"]
    if payload.scope not in (None, mcp_service.SCOPE_ORG, mcp_service.SCOPE_PERSONAL):
        raise _bad_request("scope must be 'org' or 'personal'.")
    # Only administrators create org-wide instances; everyone else's are their own. A request
    # for a personal server needs no role. Otherwise an unconfirmed role is an error: treating it
    # as "member" made an administrator's new server personal, and scope can't change later.
    if payload.scope == mcp_service.SCOPE_PERSONAL:
        scope = mcp_service.SCOPE_PERSONAL
    else:
        is_admin = await _check_user_is_admin(user_context["user_id"], request, config_service)
        scope = mcp_service.SCOPE_ORG if is_admin else mcp_service.SCOPE_PERSONAL

    registry = _get_mcp_registry(request)
    _validate_instance_config(payload, registry)
    _refuse_replaced_template(payload, registry)
    if scope == mcp_service.SCOPE_PERSONAL:
        _validate_personal_instance(payload)
        existing = await mcp_service.load_user_instances(config_service, org_id, user_context["user_id"])
        if len(existing) >= _max_personal_instances():
            raise HTTPException(
                status_code=HttpStatusCode.CONFLICT.value,
                detail=f"You can have at most {_max_personal_instances()} personal MCP servers. Remove one first.",
            )
    await _refuse_taken_name(
        config_service, payload.name, scope=scope, org_id=org_id, user_id=user_context["user_id"],
    )

    instance_id = str(uuid.uuid4())
    record = _build_instance_record(
        payload, instance_id, org_id, user_context["user_id"], registry, scope=scope,
    )
    _assert_instance_urls_allowed(record)

    success = await _save_record(config_service, mcp_service.instance_record_path(record), record)
    if not success:
        raise HTTPException(status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail="Failed to create MCP server instance.")

    await sync_capabilities(config_service, current_org_id())
    return record


@router.get("/instances/{instance_id}", dependencies=[Depends(require_scopes(OAuthScopes.MCP_READ))])
async def get_instance(request: Request, instance_id: str) -> dict[str, Any]:
    config_service = _get_config_service(request)
    user_context = _get_user_context(request)
    instance = await _get_org_instance(instance_id, config_service, user_context["org_id"], user_context["user_id"])
    if not instance:
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="MCP server instance not found.")
    await _require_manage_access(instance, user_context, request, config_service, "view")

    instance["scope"] = mcp_service.instance_scope(instance)
    owner_svc = await resolve_instance_owner_config_service(instance_id, config_service) or config_service
    instance["hasOAuthClientConfig"] = bool(
        await owner_svc.get_config(get_mcp_oauth_client_config_path(instance_id), default=None)
    )
    instance["disabledReason"] = stdio_policy.instance_disabled_reason(instance)
    return instance


# An edit replaces the whole record, so any body can change where credentials are sent or clear
# the shared one; it takes an interactive session.
@router.put("/instances/{instance_id}", dependencies=[Depends(require_interactive_session), Depends(require_scopes(OAuthScopes.MCP_WRITE))])
async def update_instance(
    request: Request,
    instance_id: str,
    payload: MCPServerInstanceConfig,
) -> dict[str, Any]:
    _refuse_delegated_stdio(request, payload)
    config_service = _get_config_service(request)
    user_context = _get_user_context(request)
    org_id = user_context["org_id"]
    existing = await _get_org_instance(instance_id, config_service, org_id, user_context["user_id"])
    if not existing:
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="MCP server instance not found.")
    await _require_manage_access(existing, user_context, request, config_service, "update")
    forbid_inherited_mcp_mutation(existing)
    read_as = copy.deepcopy(existing)  # what the edit is refused against if the stored record changed since

    registry = _get_mcp_registry(request)
    _validate_instance_config(payload, registry)
    if payload.type_id != existing.get("typeId"):
        _refuse_replaced_template(payload, registry)
    # Scope is fixed at creation: moving an instance between a user and the org would change
    # who can reach the credentials stored against it.
    scope = mcp_service.instance_scope(existing)
    if scope == mcp_service.SCOPE_PERSONAL:
        _validate_personal_instance(payload)
    # Only a new name is checked, so a server that already shares its name can still be edited.
    if _name_key(payload.name) != _name_key(existing.get("name")):
        await _refuse_taken_name(
            config_service, payload.name, scope=scope,
            org_id=org_id, user_id=user_context["user_id"], instance_id=instance_id,
        )
    record = _build_instance_record(
        payload, instance_id, org_id, user_context["user_id"], registry, existing=existing, scope=scope,
    )
    _assert_instance_urls_allowed(record)

    # An edit read from a record that changed meanwhile is refused (409) before it touches the credentials. Stored
    # tokens, env values and refresh tokens were given for the old target; sending them to a new URL, token endpoint
    # or program would hand them to someone else, so they are purged before the new target is saved, and a purge that
    # fails saves nothing (a retry purges again).
    path = mcp_service.instance_record_path(record)
    if await config_service.get_config(path, default=None, use_cache=False) != read_as:
        raise ConfigConflict(path)
    credentials_reset = _connection_target_changed(existing, record, registry)
    if credentials_reset:
        await await_or_503(_purge_instance_credentials(config_service, existing, user_context["user_id"]))
    else:
        credentials_reset = await _settle_shared_credential(config_service, existing, record)
    success = await _save_record(config_service, path, record, edited_from=read_as)
    if not success:
        raise HTTPException(status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail="Failed to update MCP server instance.")
    await sync_capabilities(config_service, current_org_id())
    return {**record, "credentialsReset": credentials_reset}


def _legacy_shared_creator(instance: dict[str, Any]) -> Optional[str]:
    """The creator whose path holds a shared credential saved before it had its own slot."""
    if instance.get(mcp_service.SHARED_CREDENTIAL_SLOT_MARKER):
        return None
    return instance.get("createdBy") or None


async def _settle_shared_credential(
    config_service: ConfigurationService, existing: dict[str, Any], record: dict[str, Any],
) -> bool:
    """Keep the shared admin credential in step with `useAdminAuth`. Returns whether it was removed.

    Switching it on or off empties the shared slot: on, so an administrator enters a credential
    meant for everyone (it never becomes the creator's personal one); off, because nobody should
    keep acting through it. Personal credentials are never touched.
    """
    shared_before = mcp_service.uses_shared_credential(existing)
    shared_after = mcp_service.uses_shared_credential(record)
    if shared_before and shared_after:
        if not existing.get(mcp_service.SHARED_CREDENTIAL_SLOT_MARKER):
            # A shared credential saved before the slot existed is read at the creator's path, and
            # only while the record is unmarked; it is never moved, so the record stays unmarked.
            record.pop(mcp_service.SHARED_CREDENTIAL_SLOT_MARKER, None)
        return False
    if shared_before == shared_after:
        return False
    shared_path = get_mcp_credentials_path(record["_id"], mcp_service.SHARED_CREDENTIAL_OWNER)
    removed = isinstance(await config_service.get_config(shared_path, default=None, use_cache=False), dict)
    if shared_before and _legacy_shared_creator(existing):
        # Sharing turned off: the shared credential still at the creator's path must not stay
        # usable as the creator's own. Removed even when a read finds nothing, to finish a retry.
        removed = removed or await await_or_503(
            mcp_service.legacy_shared_credential(existing, config_service, raise_on_error=True)
        ) is not None
        await await_or_503(legacy_records(config_service).remove(
            "mcp", org_of(record) or "", record["_id"], existing["createdBy"],
        ))
    await await_or_503(legacy_records(config_service).remove(
        "mcp", org_of(record) or "", record["_id"], mcp_service.SHARED_CREDENTIAL_OWNER,
    ))
    return removed and shared_before


# The fields a sign-in state keeps of the server it started on, enough for `mcp_service.connection_target` to tell
# whether the server's connection settings changed before the callback.
_CONNECTION_TARGET_FIELDS = (
    "typeId", "isCustom", "transport", "url", "command", "args", "authMode", "tokenUrl", "authorizationUrl",
    DECLARED_EGRESS_HOSTS,
)


def _connection_target(instance: dict[str, Any]) -> dict[str, Any]:
    """The fields `_connection_target_changed` compares, as a sign-in state stores them."""
    return {field: instance.get(field) for field in _CONNECTION_TARGET_FIELDS}


def _connection_target_changed(existing: dict[str, Any], record: dict[str, Any], registry: Optional[MCPRegistry] = None) -> bool:
    # A catalog server connects to its template's target whatever the stored copy says, so a copy that trails a release
    # moves no credential; a new type or auth mode does, and so does a new URL when the template lets the admin type it.
    return mcp_service.connection_target(existing, registry) != mcp_service.connection_target(record, registry)


async def _purge_instance_credentials(
    config_service: ConfigurationService, existing: dict[str, Any], user_id: str,
) -> None:
    await mcp_lifecycle.purge_instance_credentials(config_service, existing, user_id=user_id, new_target=True)


async def _assert_instance_not_in_use(request: Request, instance: dict[str, Any]) -> None:
    """Deleting an attached instance would make every chat with those agents fail. Fails
    closed, like toolsets: an unverifiable check blocks the delete."""
    from app.api.routes.toolsets import MAX_AGENT_NAMES_DISPLAY, _get_graph_provider

    try:
        agent_names = await _get_graph_provider(request).check_mcp_instance_in_use(instance["_id"])
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
            detail="Cannot delete the MCP server: unable to verify whether agents use it. Please try again.",
        ) from e
    if not agent_names:
        return
    shown = ", ".join(f"'{name}'" for name in agent_names[:MAX_AGENT_NAMES_DISPLAY])
    if len(agent_names) > MAX_AGENT_NAMES_DISPLAY:
        shown += f" and {len(agent_names) - MAX_AGENT_NAMES_DISPLAY} more"
    raise HTTPException(
        status_code=HttpStatusCode.CONFLICT.value,
        detail=f"Cannot delete MCP server '{instance.get('name')}': it is used by {shown}. Remove it from those agents first.",
    )


@router.post("/instances/delete-unreadable", dependencies=[Depends(require_scopes(OAuthScopes.MCP_DELETE))])
async def delete_unreadable_instances(request: Request) -> dict[str, Any]:
    """Recovery after a lost SECRET_KEY: delete the caller's org's MCP server records that cannot be read.

    An instance id is generated by the server, so an unreadable record cannot be replaced; the administrator deletes it
    and creates the server again. Needs the body ``replaceUnreadable: true`` from an interactive admin session (the
    replace-unreadable grant); a token, a non-admin or a request without the flag is refused and nothing is deleted.
    Readable records are left alone. Agents that had one attached lose it, as they could not use it either; the answer
    and each audit event name them (``deleted[].referencingAgents``), so the administrator can reattach the new server.
    """
    from app.api.routes.toolsets import _get_graph_provider

    config_service = _get_config_service(request)
    grant = current_grant()
    if grant is None:
        raise HTTPException(
            status_code=HttpStatusCode.FORBIDDEN.value,
            detail="Deleting unreadable MCP servers needs an administrator's signed-in session and replaceUnreadable: true.",
        )
    graph_provider = _get_graph_provider(request)
    # The grant's org is the verified caller's (app.config.replace_unreadable.grant_for).
    org_id = grant.org_id

    async def agents_using(instance_id: str) -> list[dict[str, str]]:
        try:
            return await graph_provider.get_agents_using_mcp_instance(instance_id, org_id)
        except Exception as e:
            # The request's line logs it once, with its class and stack.
            raise HTTPException(
                status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
                detail="Cannot delete the unreadable MCP servers: unable to list the agents that use them. Please try again.",
            ) from e

    deleted = await mcp_lifecycle.delete_unreadable_instances(config_service, org_id, agents_using)
    return {"success": True, "deleted": deleted}


@router.delete("/instances/{instance_id}", dependencies=[Depends(require_scopes(OAuthScopes.MCP_DELETE))])
async def delete_instance(request: Request, instance_id: str) -> dict[str, Any]:
    config_service = _get_config_service(request)
    user_context = _get_user_context(request)
    instance = await _get_org_instance(instance_id, config_service, user_context["org_id"], user_context["user_id"])
    if not instance:
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="MCP server instance not found.")
    await _require_manage_access(instance, user_context, request, config_service, "delete")
    forbid_inherited_mcp_mutation(instance)
    await _assert_instance_not_in_use(request, instance)

    # The record goes first and must go: if it stays, the server is still listed and usable.
    # What hangs off it is removed best-effort.
    if not await delete_config_confirmed(config_service, mcp_service.instance_record_path(instance)):
        raise HTTPException(status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail="Failed to delete MCP server instance.")
    await mcp_lifecycle.delete_instance_data(config_service, instance)
    from app.harness.mcp_hub.tool_admission import mcp_tool_admission

    await mcp_tool_admission().forget(config_service, instance_id)

    await sync_capabilities(config_service, current_org_id())
    return {"success": True, "_id": instance_id}


# ============================================================================
# Logos — custom servers only; a catalog server shows its vendor's
# ============================================================================

# Logos read at once for a listing.
_LOGO_READ_CONCURRENCY = 16
# Uploads decoded at once in this process: decoding a large image takes tens of MiB, so the rest
# wait their turn rather than adding up.
_LOGO_NORMALIZE_CONCURRENCY = 2
_LOGO_NORMALIZE_SLOTS = asyncio.Semaphore(_LOGO_NORMALIZE_CONCURRENCY)


@router.get("/logos", dependencies=[Depends(require_scopes(OAuthScopes.MCP_READ))])
async def get_logos(request: Request) -> dict[str, Any]:
    """The logos of the custom servers the caller can see, by instance id."""
    config_service = _get_config_service(request)
    user_context = _get_user_context(request)
    instances = await _visible_instances(config_service, current_org_id(), user_context["user_id"])

    async def _logo_of(instance_id: str) -> tuple[str, Optional[str]]:
        owner_svc = await resolve_instance_owner_config_service(instance_id, config_service) or config_service
        return instance_id, await mcp_logo.load_logo(owner_svc, instance_id)

    pairs = await gather_with_concurrency(
        _LOGO_READ_CONCURRENCY, *[_logo_of(i["_id"]) for i in instances if i.get("isCustom")],
    )
    return {"logos": {instance_id: logo for instance_id, logo in pairs if logo}}


async def _logo_target(request: Request, instance_id: str, config_service: ConfigurationService) -> dict[str, Any]:
    """The instance whose logo the caller may change: the same people who may edit the server."""
    user_context = _get_user_context(request)
    instance = await _get_org_instance(instance_id, config_service, current_org_id(), user_context["user_id"])
    if not instance:
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="MCP server instance not found.")
    await _require_manage_access(instance, user_context, request, config_service, "change the logo of")
    forbid_inherited_mcp_mutation(instance)
    return instance


@router.put("/instances/{instance_id}/logo", dependencies=[Depends(require_scopes(OAuthScopes.MCP_WRITE))])
async def set_instance_logo(request: Request, instance_id: str, payload: MCPServerLogoPayload) -> dict[str, Any]:
    config_service = _get_config_service(request)
    instance = await _logo_target(request, instance_id, config_service)
    if not instance.get("isCustom"):
        raise _bad_request("Only custom MCP servers take a logo. A catalog server shows its vendor's.")
    try:
        # Decoding and shrinking a large image takes long enough to stall other requests.
        async with _LOGO_NORMALIZE_SLOTS:
            logo = await asyncio.to_thread(mcp_logo.normalize_logo, payload.logo)
    except mcp_logo.LogoError as e:
        raise _bad_request(str(e)) from e
    if not await mcp_logo.save_logo(config_service, instance_id, logo):
        raise HTTPException(status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail="Failed to save the logo.")
    return {"logo": logo}


@router.delete("/instances/{instance_id}/logo", dependencies=[Depends(require_scopes(OAuthScopes.MCP_WRITE))])
async def remove_instance_logo(request: Request, instance_id: str) -> dict[str, Any]:
    config_service = _get_config_service(request)
    await _logo_target(request, instance_id, config_service)
    if not await mcp_logo.delete_logo(config_service, instance_id):
        raise HTTPException(status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail="Failed to remove the logo.")
    return {"success": True}


# ============================================================================
# Auth — API token / headers
# ============================================================================


def _assert_non_oauth_auth_mode(instance: dict[str, Any]) -> None:
    if instance.get("authMode") == MCPAuthMode.OAUTH.value:
        raise HTTPException(
            status_code=HttpStatusCode.BAD_REQUEST.value,
            detail="This instance uses OAuth — use /oauth/authorize instead.",
        )
    if instance.get("authMode") == MCPAuthMode.NONE.value:
        raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail="This instance does not require authentication.")


async def _assert_admin_owns_shared_credential(
    instance: dict[str, Any], user_context: dict[str, Any], request: Request, config_service: ConfigurationService
) -> None:
    """Shared `useAdminAuth` guard — only administrators may manage the one shared credential
    every other user/agent on this instance relies on.
    """
    if mcp_service.uses_shared_credential(instance):
        is_admin = await _check_user_is_admin(user_context["user_id"], request, config_service)
        if not is_admin:
            raise HTTPException(
                status_code=HttpStatusCode.FORBIDDEN.value,
                detail="This instance uses a shared admin credential; only administrators can manage it.",
            )


async def _assert_can_write_credentials(
    instance: dict[str, Any], user_context: dict[str, Any], request: Request, config_service: ConfigurationService
) -> None:
    """Shared guard for authenticate/credentials writes — `PUT /credentials` must enforce the
    same useAdminAuth + oauth-mode checks as `POST /authenticate` (the reference PR let
    `PUT /credentials` bypass both). Only applies to writing raw apiToken/header credentials;
    clearing credentials (disconnect) is valid for any auth mode, see
    `_assert_admin_owns_shared_credential`.
    """
    _assert_non_oauth_auth_mode(instance)
    await _assert_admin_owns_shared_credential(instance, user_context, request, config_service)


async def _shared_aware_credential_path(
    instance: dict[str, Any], caller_id: str, config_service: ConfigurationService,
) -> str:
    """The credential path a disconnect clears. A shared credential still at the creator's
    legacy path is removed there first; a failure raises, so the disconnect never reports
    success while that copy can still be found."""
    owner_id = mcp_service.credential_owner_id(instance, caller_id)
    # Chosen from the record, not from a read: a retry after a partial removal reads nothing (the
    # binding is revoked) while the raw copy may remain.
    if owner_id == mcp_service.SHARED_CREDENTIAL_OWNER and _legacy_shared_creator(instance):
        await await_or_503(legacy_records(config_service).remove(
            "mcp", current_org_id(), instance["_id"], instance["createdBy"], user_id=caller_id
        ))
    return get_mcp_credentials_path(instance["_id"], owner_id)


def _filter_stdio_env(
    instance: dict[str, Any],
    env_payload: Optional[dict[str, str]],
) -> dict[str, str]:
    """Keep only allowlisted, non-empty env entries from the authenticate payload."""
    if not env_payload:
        return {}
    allowed = set(instance.get("requiredEnv") or []) | set(instance.get("optionalEnv") or [])
    filtered: dict[str, str] = {}
    for key, value in env_payload.items():
        if key not in allowed or value is None:
            continue
        trimmed = str(value).strip()
        if trimmed:
            filtered[key] = trimmed
    return filtered


# A server can echo the credential in its errors, and a sent value this short is masked there only
# where it stands alone (log_redaction.redact_values), so it is refused here.
_MIN_CREDENTIAL_CHARS = 4


def _refuse_short_credential(field: str, value: Optional[str]) -> None:
    """For a header value, its last word: the key part of ``Token <key>``, which may be echoed alone."""
    words = (value or "").split()
    if value and len((words or [""])[-1]) < _MIN_CREDENTIAL_CHARS:
        what = f"The last word of {field}" if len(words) > 1 else field
        raise HTTPException(
            status_code=HttpStatusCode.BAD_REQUEST.value,
            detail=f"{what} must be at least {_MIN_CREDENTIAL_CHARS} characters.",
        )


def _build_credential_record(instance: dict[str, Any], payload: AuthenticateRequest, user_id: str, org_id: str) -> dict[str, Any]:
    auth_mode = instance.get("authMode")
    credentials: dict[str, Any] = {}
    if auth_mode == MCPAuthMode.API_TOKEN.value:
        filtered_env = _filter_stdio_env(instance, payload.env)
        _refuse_short_credential("apiToken", payload.api_token)
        if payload.api_token:
            credentials["apiToken"] = payload.api_token
        if filtered_env:
            credentials["env"] = filtered_env

        required_env = list(instance.get("requiredEnv") or [])
        if instance.get("transport") == MCPTransport.STDIO.value and required_env:
            effective = dict(filtered_env)
            if payload.api_token:
                effective.setdefault(required_env[0], payload.api_token)
            missing = [key for key in required_env if not effective.get(key)]
            if missing:
                raise HTTPException(
                    status_code=HttpStatusCode.BAD_REQUEST.value,
                    detail=f"Missing required credentials: {', '.join(missing)}",
                )
        elif not payload.api_token:
            raise HTTPException(
                status_code=HttpStatusCode.BAD_REQUEST.value,
                detail="apiToken is required for this instance.",
            )
    elif auth_mode == MCPAuthMode.HEADERS.value:
        if not payload.header_value:
            raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail="headerValue is required for this instance.")
        _refuse_short_credential("headerValue", payload.header_value)
        credentials = {
            "headerName": instance.get("headerName") or "Authorization",
            "headerValue": payload.header_value,
        }

    now_ms = get_epoch_timestamp_in_ms()
    return {
        "instanceId": instance["_id"],
        "userId": user_id,
        "orgId": org_id,
        "authMode": auth_mode,
        "isAuthenticated": True,
        "credentials": credentials,
        "updatedAt": now_ms,
        # A new record, unlike a token refresh: tools cached with the old one are a miss.
        "connectedAt": now_ms,
    }


@router.post(
    "/instances/{instance_id}/authenticate",
    dependencies=[Depends(require_scopes(OAuthScopes.MCP_WRITE))],
)
async def authenticate_instance(
    request: Request,
    instance_id: str,
    payload: AuthenticateRequest,
) -> dict[str, Any]:
    config_service = _get_config_service(request)
    user_context = _get_user_context(request)
    org_id, user_id = user_context["org_id"], user_context["user_id"]

    instance = await _get_org_instance(instance_id, config_service, user_context["org_id"], user_context["user_id"])
    if not instance:
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="MCP server instance not found.")

    await _assert_can_write_credentials(instance, user_context, request, config_service)
    owner_id = mcp_service.credential_owner_id(instance, user_id)
    record = _build_credential_record(instance, payload, owner_id, org_id)
    record[FINGERPRINT_FIELD] = await mcp_service.current_target_fingerprint(instance, config_service)

    success = await legacy_records(config_service).save("mcp", org_id, instance_id, owner_id, record, user_id=user_id)
    if not success:
        raise HTTPException(status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail="Failed to save credentials.")
    return {"success": True, "isAuthenticated": True}


@router.put(
    "/instances/{instance_id}/credentials",
    dependencies=[Depends(require_scopes(OAuthScopes.MCP_WRITE))],
)
async def update_credentials(
    request: Request,
    instance_id: str,
    payload: AuthenticateRequest,
) -> dict[str, Any]:
    # Reuses the exact same guard + record-building as authenticate — the reference PR
    # duplicated (and under-guarded) this path.
    return await authenticate_instance(request, instance_id, payload)


@router.delete(
    "/instances/{instance_id}/credentials",
    dependencies=[Depends(require_scopes(OAuthScopes.MCP_DELETE))],
)
async def remove_credentials(request: Request, instance_id: str) -> dict[str, Any]:
    """Disconnect the caller's stored credentials/tokens, regardless of auth mode — an
    OAuth-authenticated instance must be disconnectable the same way an API-token one is.
    """
    config_service = _get_config_service(request)
    user_context = _get_user_context(request)
    user_id = user_context["user_id"]

    instance = await _get_org_instance(instance_id, config_service, user_context["org_id"], user_context["user_id"])
    if not instance:
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="MCP server instance not found.")
    await _assert_admin_owns_shared_credential(instance, user_context, request, config_service)

    cred_path = await _shared_aware_credential_path(instance, user_id, config_service)
    await await_or_503(legacy_records(config_service).remove(
        "mcp", current_org_id(), instance_id, cred_path.rsplit("/", 1)[-1], user_id=user_id
    ))
    if instance.get("authMode") == MCPAuthMode.OAUTH.value:
        # Mirrors `reauthenticate_instance` — only the legacy per-owner DCR client is this
        # caller's alone to clear; the shared per-instance DCR client survives for other
        # authenticated users/agents on this instance.
        await await_or_503(delete_config_or_raise(config_service, get_mcp_dcr_client_path(instance_id, user_id)))

    from app.connectors.core.base.token_service.startup_service import startup_service

    refresh_service = startup_service.get_mcp_token_refresh_service()
    if refresh_service:
        refresh_service.cancel_refresh_task(cred_path)

    return {"success": True}


@router.post(
    "/instances/{instance_id}/auto-authenticate",
    dependencies=[Depends(require_scopes(OAuthScopes.MCP_WRITE))],
)
async def auto_authenticate_instance(request: Request, instance_id: str) -> dict[str, Any]:
    """Adopt the admin's shared credential for a `useAdminAuth` instance (verifies it exists first)."""
    config_service = _get_config_service(request)
    user_context = _get_user_context(request)

    instance = await _get_org_instance(instance_id, config_service, user_context["org_id"], user_context["user_id"])
    if not instance:
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="MCP server instance not found.")
    if not mcp_service.uses_shared_credential(instance):
        raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail="This instance does not use a shared admin credential.")

    admin_record = await await_or_503(
        mcp_service.resolve_effective_user_auth(instance, user_context["user_id"], config_service, raise_on_error=True)
    )
    if not isinstance(admin_record, dict) or not admin_record.get("isAuthenticated"):
        raise HTTPException(
            status_code=HttpStatusCode.CONFLICT.value,
            detail="The administrator has not configured shared credentials for this instance yet.",
        )
    return {"success": True, "isAuthenticated": True}


@router.post(
    "/instances/{instance_id}/reauthenticate",
    dependencies=[Depends(require_scopes(OAuthScopes.MCP_WRITE))],
)
async def reauthenticate_instance(request: Request, instance_id: str) -> dict[str, Any]:
    """Clear the caller's stored credentials/tokens for this instance, forcing re-auth."""
    config_service = _get_config_service(request)
    user_context = _get_user_context(request)
    user_id = user_context["user_id"]

    instance = await _get_org_instance(instance_id, config_service, user_context["org_id"], user_context["user_id"])
    if not instance:
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="MCP server instance not found.")
    await _assert_admin_owns_shared_credential(instance, user_context, request, config_service)

    cred_path = await _shared_aware_credential_path(instance, user_id, config_service)
    await await_or_503(legacy_records(config_service).remove(
        "mcp", current_org_id(), instance_id, cred_path.rsplit("/", 1)[-1], user_id=user_id
    ))
    # Only the legacy per-owner DCR client is this caller's alone to clear — the shared
    # per-instance client (if this instance uses one) is relied on by every other
    # authenticated user/agent and must survive a single caller's reauthenticate.
    await await_or_503(delete_config_or_raise(config_service, get_mcp_dcr_client_path(instance_id, user_id)))

    from app.connectors.core.base.token_service.startup_service import startup_service

    refresh_service = startup_service.get_mcp_token_refresh_service()
    if refresh_service:
        refresh_service.cancel_refresh_task(cred_path)

    return {"success": True}


# ============================================================================
# OAuth + DCR
# ============================================================================


def _resolve_oauth_endpoints(
    instance: dict[str, Any], discovered: Optional[DiscoveredOAuthMetadata]
) -> tuple[Optional[str], Optional[str]]:
    """Pick the authorization/token endpoints to use.

    Catalog instances copy `authorizationUrl`/`tokenUrl` verbatim from the template at
    creation time and an admin never edits them directly — for those, a live discovery
    result is authoritative (this is what fixes Notion/Atlassian, whose templates used to
    point at their *direct*-OAuth endpoints, not the ones fronting their MCP servers).

    Custom instances expose these as admin-editable fields — for those, the admin's
    explicit value wins, with discovery only filling in what's left blank.
    """
    stored_authorization_url = instance.get("authorizationUrl")
    stored_token_url = instance.get("tokenUrl")
    discovered_authorization_url = discovered.authorization_endpoint if discovered else None
    discovered_token_url = discovered.token_endpoint if discovered else None

    if instance.get("isCustom"):
        return (
            stored_authorization_url or discovered_authorization_url,
            stored_token_url or discovered_token_url,
        )
    return (
        discovered_authorization_url or stored_authorization_url,
        discovered_token_url or stored_token_url,
    )


class _SignInClient(NamedTuple):
    client_id: str
    client_secret: Optional[str]
    is_dcr: bool
    auth_method: str
    # PipesHub's Client ID Metadata Document URL as the client (`app.agents.mcp.cimd`).
    metadata_document: bool = False


async def _client_metadata_document(
    config_service: ConfigurationService, discovered: Optional[DiscoveredOAuthMetadata], redirect_uri: str,
) -> Optional[str]:
    """PipesHub's Client ID Metadata Document URL, when this sign-in can use it as its client:
    the server supports it and hasn't refused it, it isn't switched off, and the public address
    is https and serves it."""
    if not cimd.enabled() or discovered is None or not cimd.supported_by(discovered):
        return None
    if await cimd.refused_by(config_service, cimd.server_key(discovered)):
        return None
    frontend = await _get_configured_frontend_base_url(config_service)
    if not frontend.lower().startswith("https://"):
        return None
    url = cimd.client_metadata_url(frontend)
    return url if await cimd.document_is_served(url, redirect_uri) else None


async def _resolve_oauth_client(
    config_service: ConfigurationService,
    instance_id: str,
    owner_id: str,
    redirect_uri: str,
    discovered: Optional[DiscoveredOAuthMetadata],
    authorization_url: Optional[str],
    token_url: Optional[str],
    *,
    policy: MCPUrlPolicy,
    request: Request,
) -> _SignInClient:
    """The client a new sign-in uses: the admin's static app, then a legacy per-owner DCR client,
    then the shared DCR client while it still fits (`_dcr_client_fits`), then PipesHub's client
    metadata document where the server takes one, then a new registration into the shared path.
    A client that works is never replaced by the document; it only saves registering one.

    The tokens record which client issued them (`OAuthTokens.client_id`) and how it
    authenticated, so refresh uses that exact client whatever is configured later; that's
    what lets a static app an administrator adds later take over new sign-ins.
    """
    static_client = await mcp_token_refresh.static_oauth_client(config_service, instance_id)
    if static_client:
        auth_method = dcr_module.preferred_token_auth_method(
            discovered.token_endpoint_auth_methods_supported if discovered else None,
        )
        return _SignInClient(static_client["clientId"], static_client.get("clientSecret"), False, auth_method)

    legacy_dcr = await config_service.get_config(get_mcp_dcr_client_path(instance_id, owner_id), default=None)
    if isinstance(legacy_dcr, dict) and legacy_dcr.get("clientId"):
        return _SignInClient(legacy_dcr["clientId"], legacy_dcr.get("clientSecret"), True, _registered_auth_method(legacy_dcr))

    shared_path = get_mcp_shared_dcr_client_path(instance_id)
    shared_dcr = await config_service.get_config(shared_path, default=None, use_cache=False)
    shared_exists = isinstance(shared_dcr, dict) and bool(shared_dcr.get("clientId"))
    if shared_exists and _dcr_client_fits(shared_dcr, redirect_uri):
        return _SignInClient(shared_dcr["clientId"], shared_dcr.get("clientSecret"), True, _registered_auth_method(shared_dcr))

    if document := await _client_metadata_document(config_service, discovered, redirect_uri):
        return _SignInClient(document, None, False, TokenEndpointAuthMethod.NONE.value, metadata_document=True)

    if discovered and discovered.registration_endpoint:
        try:
            dcr_client = await dcr_module.register_dynamic_client(
                registration_endpoint=discovered.registration_endpoint,
                redirect_uri=redirect_uri,
                authorization_url=authorization_url or discovered.authorization_endpoint or "",
                token_url=token_url or discovered.token_endpoint or "",
                policy=policy,
                auth_methods_supported=discovered.token_endpoint_auth_methods_supported,
            )
        except dcr_module.DCRError as e:
            # `DCRError`'s message embeds the registration endpoint's raw response body (see
            # `dcr.register_dynamic_client`): it goes neither to our API caller nor on the line.
            # A provider that is down is degraded; any other refusal needs an administrator.
            if classify_mcp_failure(e) is MCPFailureReason.BLOCKED:
                raise _refused_by_policy(request, e, reason="dcr_failed", sign_in=True) from e
            cls = mcp_error_class(e)
            raise _hand_over_mcp_failure(
                request, e, status=HttpStatusCode.BAD_GATEWAY.value,
                detail="Dynamic client registration with the OAuth provider failed. Ask an administrator to configure a static OAuth app instead.",
                reason="dcr_failed", error_class=cls if cls in _UPSTREAM_CLASSES else "misconfigured", coded=True,
            ) from e
        # One shared registration per instance, not one per owner — every subsequent
        # owner (any user/agent) reuses this same client instead of registering their own.
        record = dcr_client.model_dump(by_alias=True)
        if shared_exists:
            logger.info("Replacing the registered OAuth client for an MCP instance")
            if not _dcr_secret_expired(shared_dcr):
                # It no longer fits new sign-ins, but the tokens it issued may still refresh.
                record[mcp_token_refresh.PREVIOUS_CLIENT_FIELD] = {
                    key: value for key, value in shared_dcr.items() if key != mcp_token_refresh.PREVIOUS_CLIENT_FIELD
                }
            replaced_id = shared_dcr.get("clientId")
            lost = {"to": None}

            def replace_registration(current: Any) -> Any:  # noqa: ANN401
                # Only the registration this request replaced: another request that registered a client meanwhile wins.
                if not isinstance(current, dict) or current.get("clientId") != replaced_id:
                    lost["to"] = current
                    return NO_CHANGE
                lost["to"] = None
                return record

            saved = await update_config_changed(config_service, shared_path, replace_registration)
            winner = lost["to"]
            if isinstance(winner, dict) and winner.get("clientId"):
                return _SignInClient(winner["clientId"], winner.get("clientSecret"), True, _registered_auth_method(winner))
        else:
            saved = await config_service.create_config_if_absent(shared_path, record)
            if not saved:
                # Someone registered at the same moment: use theirs, so there's still one client.
                # An unreadable winner must not be overwritten.
                winner = await config_service.get_config(shared_path, default=None, use_cache=False, raise_on_error=True)
                if isinstance(winner, dict) and winner.get("clientId"):
                    return _SignInClient(winner["clientId"], winner.get("clientSecret"), True, _registered_auth_method(winner))
                lost_to: dict[str, Any] = {}

                def register(current: Any) -> Any:  # noqa: ANN401
                    # A client that appeared since is the winner: used, not overwritten.
                    if isinstance(current, dict) and current.get("clientId"):
                        lost_to.update(current)
                        return NO_CHANGE
                    return record

                saved = await update_config_changed(config_service, shared_path, register)
                if lost_to:
                    return _SignInClient(lost_to["clientId"], lost_to.get("clientSecret"), True, _registered_auth_method(lost_to))
        if not saved:
            # The callback reads the secret from here; without it the sign-in can't finish.
            raise HTTPException(
                status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value,
                detail="Failed to save the OAuth client registration. Please try again.",
            )
        return _SignInClient(dcr_client.client_id, dcr_client.client_secret, True, _registered_auth_method(record))

    raise HTTPException(
        status_code=HttpStatusCode.CONFLICT.value,
        detail=(
            "No OAuth client is configured for this instance and it does not support dynamic "
            f"client registration. Ask an administrator to configure an OAuth app with redirect URI: {redirect_uri}"
        ),
    )


async def _granted_scopes(config_service: ConfigurationService, instance_id: str, owner_id: str) -> list[str]:
    """The scopes the owner's current tokens were granted (RFC 6749 §5.1 `scope`)."""
    record = await config_service.get_config(get_mcp_credentials_path(instance_id, owner_id), default=None, use_cache=False)
    tokens = record.get("oauthTokens") if isinstance(record, dict) else None
    granted = tokens.get("scope") if isinstance(tokens, dict) else None
    return challenge_scopes({"scope": granted}) if isinstance(granted, str) else []


def _registered_auth_method(record: dict[str, Any]) -> str:
    # Clients registered before the method was recorded were all registered for client_secret_post.
    return record.get("tokenEndpointAuthMethod") or TokenEndpointAuthMethod.CLIENT_SECRET_POST.value


def _sign_in_address_not_web() -> HTTPException:
    return HTTPException(
        status_code=HttpStatusCode.BAD_GATEWAY.value,
        detail={
            "reasonCode": "sign_in_address_invalid",
            "message": "The server's sign-in address is not a web address, so it can't be opened.",
        },
    )


async def _build_oauth_authorization_url(
    config_service: ConfigurationService,
    instance: dict[str, Any],
    instance_id: str,
    owner_id: str,
    org_id: str,
    base_url: Optional[str],
    *,
    request: Request,
    initiated_by: str,
    owner_type: str,
    registry: Optional[MCPRegistry] = None,
    desktop: bool = False,
) -> dict[str, Any]:
    """Core DCR-or-static-client OAuth authorize flow, shared by the per-user and
    agent-key (`/agents/{agent_key}/...`) routes. `owner_id` is a plain user for the
    former, an agentKey for the latter — the resulting state record's `userId` field
    is exactly what `/oauth/callback` uses to persist tokens at
    `/services/mcp/credentials/{instanceId}/{owner_id}`.

    `initiated_by` is the *authenticated caller* (always a real user, even for the
    agent-key path) who started this authorize request — `/oauth/callback` rejects a
    callback whose caller doesn't match, so one signed-in session can't complete an
    authorization someone else's browser started.
    """
    if instance.get("authMode") != MCPAuthMode.OAUTH.value:
        raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail="This instance does not use OAuth.")

    # `base_url` is accepted for older clients but no longer shapes the redirect URI.
    del base_url
    redirect_uri = await _mcp_oauth_redirect_uri(config_service)

    # Discover live metadata *before* resolving endpoints/client, not only as a DCR
    # fallback — a configured static client used to skip discovery entirely and fall back
    # to the (for catalog instances, often wrong) stored authorizationUrl/tokenUrl.
    policy = MCPUrlPolicy.for_instance(instance)
    discovered: Optional[DiscoveredOAuthMetadata] = None
    if instance.get("url"):
        discovered = await dcr_module.discover_oauth_metadata(
            instance["url"], policy=policy, sse=instance.get("transport") == MCPTransport.SSE.value,
        )

    authorization_url, token_url = _resolve_oauth_endpoints(instance, discovered)
    if authorization_url and not is_web_url(authorization_url):
        raise _sign_in_address_not_web()
    # Before any client is registered. Only when that server is the one signing in: an
    # administrator's own endpoints may belong to another.
    if discovered and discovered.refuses_s256_pkce and authorization_url == discovered.authorization_endpoint:
        raise HTTPException(
            status_code=HttpStatusCode.BAD_GATEWAY.value,
            detail={
                "reasonCode": "pkce_unsupported",
                "message": "The server's sign-in provider doesn't support PKCE with S256, which PipesHub requires, so it can't be used.",
            },
        )
    # The secret is intentionally discarded here — see the state_record comment below on why
    # it is re-resolved at callback/exchange time instead of being carried through this flow.
    client = await _resolve_oauth_client(
        config_service, instance_id, owner_id, redirect_uri, discovered, authorization_url, token_url,
        policy=policy, request=request,
    )
    client_id = client.client_id

    if not authorization_url or not token_url:
        raise HTTPException(status_code=HttpStatusCode.CONFLICT.value, detail="This instance is missing OAuth authorization/token URLs.")

    # Admin-configured scopes win; otherwise, as the MCP authorization spec orders them, the ones
    # the server's 401 asked for, then the ones its own metadata lists; otherwise none. Never the
    # authorization server's list: it covers every application it serves, so the user would be
    # asked to grant all of them.
    scopes = (
        instance.get("scopes")
        or (discovered.challenge_scopes if discovered else None)
        or (discovered.resource_scopes if discovered else None)
        or None
    )
    if needed := await step_up.step_up_scopes(config_service, instance_id, owner_id):
        # What a 403 asked for, on top of what the sign-in already has, so it isn't narrowed.
        scopes = list(dict.fromkeys([*(scopes or []), *await _granted_scopes(config_service, instance_id, owner_id), *needed]))
    # RFC 8707, sent only to a server that publishes RFC 9728 metadata: some identity
    # providers (Entra ID's v2 endpoints) reject an unknown `resource` outright.
    resource = discovered.resource if discovered else None

    state = dcr_module.generate_state()
    code_verifier = dcr_module.generate_code_verifier()
    code_challenge = dcr_module.generate_code_challenge(code_verifier)

    state_record = {
        "instanceId": instance_id,
        "userId": owner_id,
        "orgId": org_id,
        "initiatedBy": initiated_by,
        "ownerType": owner_type,
        "codeVerifier": code_verifier,
        "isDcr": client.is_dcr,
        "clientId": client_id,
        "tokenEndpointAuthMethod": client.auth_method,
        # clientSecret is deliberately NOT persisted here — /oauth/callback re-resolves it
        # from the DCR/static client store at exchange time, so a rotated admin secret (or
        # an expired DCR registration) fails loudly instead of a stale copy silently working.
        "tokenUrl": token_url,
        "redirectUri": redirect_uri,
        "resource": resource,
        "expiresAt": get_epoch_timestamp_in_ms() + SIGN_IN_STATE_TTL_SECONDS * 1000,
        # The target this sign-in is for: tokens obtained here are stamped with it, and not saved if the target moved meanwhile.
        FINGERPRINT_FIELD: await mcp_service.current_target_fingerprint(instance, config_service),
        # The server as this sign-in found it: the callback saves nothing once its connection settings changed.
        "target": _connection_target(instance),
    }
    if client.metadata_document and discovered is not None:
        # The callback remembers a refusal for this server, so its next sign-in registers instead.
        state_record.update({"clientKind": "cimd", "authorizationServer": cimd.server_key(discovered)})

    # Resolved from the template rather than the stored instance so instances created
    # before a template gained these params still get them.
    type_id = instance.get("typeId")
    template = registry.get_template(type_id) if registry and type_id else None

    try:
        authorization_redirect_url = dcr_module.build_authorization_url(
            authorization_url=authorization_url,
            client_id=client_id,
            redirect_uri=redirect_uri,
            state=mark_desktop_state(state, desktop=desktop),
            scopes=scopes,
            code_challenge=code_challenge,
            extra_params=template.authorization_params if template else None,
            resource=resource,
        )
    except dcr_module.InvalidOAuthEndpointError as e:
        raise _sign_in_address_not_web() from e
    # Stored only once the URL it belongs to is known to be safe to open. The store expires
    # the state itself; the refresh service's sweep only catches records from before TTLs.
    await config_service.create_config_if_absent(
        get_mcp_oauth_state_path(state), state_record, ttl_seconds=SIGN_IN_STATE_TTL_SECONDS,
    )
    return {"authorizationUrl": authorization_redirect_url}


@router.get(
    "/instances/{instance_id}/oauth/authorize",
    dependencies=[Depends(require_scopes(OAuthScopes.MCP_READ))],
)
async def get_oauth_authorization_url(
    request: Request,
    instance_id: str,
    base_url: Optional[str] = Query(default=None, alias="baseUrl"),
    *,
    desktop: Annotated[bool, Query()] = False,
) -> dict[str, Any]:
    config_service = _get_config_service(request)
    user_context = _get_user_context(request)
    org_id, user_id = user_context["org_id"], user_context["user_id"]

    instance = await _get_org_instance(instance_id, config_service, user_context["org_id"], user_context["user_id"])
    if not instance:
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="MCP server instance not found.")

    return await _build_oauth_authorization_url(
        config_service, instance, instance_id, user_id, org_id, base_url,
        request=request, initiated_by=user_id, owner_type="user", registry=_get_mcp_registry(request), desktop=desktop,
    )


@router.post("/oauth/discover", dependencies=[Depends(require_scopes(OAuthScopes.MCP_WRITE))])
async def discover_oauth_metadata_endpoint(request: Request, payload: OAuthDiscoveryRequest) -> dict[str, Any]:
    """Does this MCP server support OAuth dynamic client registration, and if so, what are
    its real endpoints? Needed by the config panel in *create* mode, before an instance (and
    therefore a stored authorizationUrl/tokenUrl) exists, and to correct a catalog
    template's endpoints in edit mode.

    This fetches a caller-supplied URL from inside the cluster, so it runs under the policy
    of the instance the caller could create: an administrator's (org) or a user's own
    (personal, public-only).
    """
    config_service = _get_config_service(request)
    user_context = _get_user_context(request)
    is_admin = await _check_user_is_admin(user_context["user_id"], request, config_service)
    # The URL is the caller's own, typed into the config panel, so its host is trusted as an
    # instance's would be; anything its metadata names is not.
    policy = MCPUrlPolicy.for_instance(
        {"url": payload.url, **({} if is_admin else {"scope": mcp_service.SCOPE_PERSONAL})},
    )
    try:
        await dcr_module.assert_discovery_target_allowed(payload.url, allow_private=policy.private_ok(payload.url))
    except dcr_module.DiscoveryBlockedError as e:
        raise _bad_request(str(e)) from e

    metadata = await dcr_module.discover_oauth_metadata(payload.url, policy=policy)
    if metadata is None:
        # Distinct from "confirmed no DCR" — nothing could be discovered at all (network
        # error, timeout, or the server simply publishes no RFC 8414/9728 metadata). The
        # caller should treat DCR support as unknown, not as a confirmed "false".
        return {
            "metadataFound": False,
            "supportsDcr": False,
            "authorizationEndpoint": None,
            "tokenEndpoint": None,
            "registrationEndpoint": None,
            "scopesSupported": [],
            "redirectUri": await _displayed_redirect_uri(config_service),
        }
    redirect_uri = await _displayed_redirect_uri(config_service)
    # "No app needed": PipesHub's client metadata document serves as well as registering one.
    automatic = metadata.supports_dcr or bool(
        redirect_uri and await _client_metadata_document(config_service, metadata, redirect_uri)
    )
    return {
        "metadataFound": True,
        "supportsDcr": automatic,
        "authorizationEndpoint": metadata.authorization_endpoint,
        "tokenEndpoint": metadata.token_endpoint,
        "registrationEndpoint": metadata.registration_endpoint,
        "scopesSupported": metadata.scopes_supported,
        "redirectUri": redirect_uri,
    }


# What a provider answers when it won't take a client: for PipesHub's client metadata document,
# the next sign-in at that server registers one instead.
_CLIENT_REFUSALS = frozenset({"invalid_client", "unauthorized_client", "invalid_request"})


async def _note_a_refused_client_document(
    config_service: ConfigurationService, state: Optional[str], error: str, caller_id: Optional[str],
) -> None:
    """Only for a sign-in this caller started; its state is left for the provider's answer."""
    if error not in _CLIENT_REFUSALS or not state or not caller_id:
        return
    try:
        record = await config_service.get_config(get_mcp_oauth_state_path(state), default=None, use_cache=False)
    except SecretUnavailable:
        raise
    except Exception as e:
        error_class.log_failure(logger, "mcp.route.failed", e, op="read_sign_in_state")
        return
    if isinstance(record, dict) and record.get("clientKind") == "cimd" and record.get("initiatedBy") == caller_id:
        await cimd.remember_refusal(config_service, record.get("authorizationServer") or "")


async def _resolve_oauth_client_secret(
    config_service: ConfigurationService,
    instance_id: str,
    owner_id: str,
    client_id: str,
    is_dcr: bool,
) -> Optional[str]:
    """Re-resolve the client secret at token-exchange time rather than trusting a copy
    persisted on the authorize-time state record (see `_build_oauth_authorization_url`).

    Raises:
        ValueError: the client this authorization started against can no longer be found
            (an admin rotated/removed the OAuth app, or a DCR registration expired) — the
            caller turns this into a `{"success": False, ...}` response like every other
            callback failure mode, rather than a raw 5xx.
    """
    if is_dcr:
        for path in (get_mcp_dcr_client_path(instance_id, owner_id), get_mcp_shared_dcr_client_path(instance_id)):
            record = await config_service.get_config(path, default=None)
            for client in mcp_token_refresh.registered_clients(record):
                if client["clientId"] == client_id:
                    return client.get("clientSecret")
        raise ValueError(
            "The dynamically-registered OAuth client for this authorization could no longer be found."
        )

    static_client = await config_service.get_config(get_mcp_oauth_client_config_path(instance_id), default=None)
    if isinstance(static_client, dict) and static_client.get("clientId") == client_id:
        return static_client.get("clientSecret")

    owner_svc = await resolve_instance_owner_config_service(instance_id, config_service)
    if owner_svc is not None and owner_svc is not config_service:
        parent_client = await owner_svc.get_config(get_mcp_oauth_client_config_path(instance_id), default=None)
        if isinstance(parent_client, dict) and parent_client.get("clientId") == client_id:
            return parent_client.get("clientSecret")

    raise ValueError("The OAuth app configuration for this instance changed during authorization.")


# RFC 6749 §5.2 refusals of a code exchange, worded for the person connecting. Our own words: the
# provider's description can echo the request. The code is named, so it can be looked up.
_EXCHANGE_REFUSALS: dict[str, str] = {
    "invalid_client": (
        "The sign-in provider rejected this server's OAuth app: its client ID or client secret is wrong. "
        "An administrator can correct them in the server's settings, then connect again."
    ),
    "unauthorized_client": (
        "The sign-in provider doesn't allow this server's OAuth app to sign in this way. "
        "Check the app's settings with the provider."
    ),
    "invalid_grant": (
        "The sign-in provider didn't accept the sign-in code: it may have expired or been used already, "
        "or the redirect URI registered for the app doesn't match. Try connecting again."
    ),
    "invalid_scope": "The sign-in provider refused the permissions this server asks for.",
    "invalid_request": "The sign-in provider refused the token request. Try connecting again.",
    "unsupported_grant_type": "The sign-in provider doesn't allow this kind of sign-in for this app.",
}


# The provider answered, but with a token we can't use: every new attempt gets the same answer.
_MALFORMED_TOKEN_MESSAGE = (
    "The sign-in provider sent an invalid token, so connecting again won't help. "
    "Ask your administrator to check this server's OAuth app with the provider."
)


def _token_exchange_failure_message(error_code: Optional[str], *, registered_client: bool) -> str:
    """What the sign-in window says when the provider refuses the code exchange.
    `registered_client`: PipesHub's own registration or client document, which the next sign-in
    replaces by itself, rather than an administrator's app."""
    code = (error_code or "").lower()
    if code == "invalid_client" and registered_client:
        return (
            "The sign-in provider no longer accepts PipesHub's registered client. Connect again, and "
            "PipesHub registers a new one. (The provider answered invalid_client.)"
        )
    for known, message in _EXCHANGE_REFUSALS.items():
        if code == known:
            return f"{message} (The provider answered {known}.)"
    return "Failed to exchange the authorization code for tokens. Please try connecting again."


def _callback_failure(
    request: Request, response: dict[str, Any], exc: BaseException | None = None, *, error_class: str | None = None,
) -> dict[str, Any]:
    """``response``, the callback's failure body, with the failure marked for the request's line: the body's
    ``error`` is the reason, so the line and the sign-in window agree."""
    mark_request_failure(request, exc, error_class=error_class, reason=response["error"], include_error_text=False)
    return response


def _server_changed(request: Request) -> dict[str, Any]:
    return _callback_failure(request, {
        "success": False,
        "error": "server_changed",
        "errorMessage": (
            "This server was changed or removed while you were signing in, so the sign-in wasn't saved. "
            "Please connect again."
        ),
    }, error_class="conflict")


@router.get("/oauth/callback", dependencies=[Depends(require_scopes(OAuthScopes.MCP_WRITE))])
async def handle_oauth_callback(
    request: Request,
    code: Optional[str] = Query(default=None),
    state: Optional[str] = Query(default=None),
    error: Optional[str] = Query(default=None),
) -> dict[str, Any]:
    config_service = _get_config_service(request)
    # Same extraction as `_get_user_context`, but without raising 401 — this route always
    # responds with a 200 + `{"success": false, ...}` body on any failure (including "no
    # caller identity"), matching every other error branch below.
    caller_user = getattr(request.state, "user", {}) or {}
    caller_id = caller_user.get("userId")
    state = strip_desktop_state(state)

    if error:
        await _note_a_refused_client_document(config_service, state, error, caller_id)
        # The raw parameter is anyone's input: only a code a spec defines goes on the line.
        add_request_log_fields(request, oauth_error=authorization_error_code(error))
        mark_request_failure(request, error_class=authorization_error_class(error), reason="provider_error")
        return {"success": False, "error": error, "errorMessage": f"OAuth provider returned an error: {error}"}
    if not code or not state:
        return _callback_failure(
            request, {"success": False, "error": "missing_params", "errorMessage": "Missing code or state parameter."},
            error_class="bad_request",
        )

    state_path = get_mcp_oauth_state_path(state)
    claim_path = get_mcp_oauth_state_claim_path(state)
    state_record = await config_service.get_config(state_path, default=None, use_cache=False)
    if not isinstance(state_record, dict):
        # Started on an older server: claimed where that server claims it, so the two can't both
        # use one state during a rolling deploy.
        state_path = get_mcp_unhashed_oauth_state_path(state)
        claim_path = get_mcp_unhashed_oauth_state_claim_path(state)
        state_record = await config_service.get_config(state_path, default=None, use_cache=False)
    if not isinstance(state_record, dict):
        return _callback_failure(
            request,
            {"success": False, "error": "invalid_state", "errorMessage": "Invalid or expired authorization state."},
            error_class="bad_request",
        )

    if state_record.get("expiresAt", 0) < get_epoch_timestamp_in_ms():
        return _callback_failure(
            request,
            {"success": False, "error": "expired_state", "errorMessage": "The authorization request expired. Please try again."},
            error_class="bad_request",
        )

    # Bind the callback to whoever's session started it — without this, anyone who could
    # guess or intercept a valid `state` value could complete someone else's authorization
    # and have the resulting tokens attributed to the original initiator's credential
    # record. A state record predating this field is treated as unbound and rejected; the
    # 10-minute TTL means nothing long-lived survives a deploy of this change.
    # Checked before the state is consumed: otherwise anyone holding the value could burn
    # the initiator's sign-in.
    initiated_by = state_record.get("initiatedBy")
    instance_id = state_record.get("instanceId")
    org_id = state_record.get("orgId")
    bind_request_log_fields(
        request, mcp_server_id=instance_id,
        agent_id=state_record.get("userId") if state_record.get("ownerType") == "agent" else None,
    )
    # The org check also covers a user moved between orgs mid-flow.
    if not initiated_by or initiated_by != caller_id or not org_id or org_id != caller_user.get("orgId"):
        return _callback_failure(request, {
            "success": False,
            "error": "caller_mismatch",
            "errorMessage": "This authorization was not started from the current session. Please try connecting again.",
        }, error_class="forbidden")

    # Single-use. Read-then-delete let two concurrent callbacks both pass, and etcd's delete
    # doesn't say whether the key existed, so the claim is an atomic create instead.
    claimed = await config_service.create_config_if_absent(
        claim_path, {"claimedBy": caller_id}, ttl_seconds=SIGN_IN_STATE_TTL_SECONDS,
    )
    await config_service.delete_config(state_path)
    if not claimed:
        return _callback_failure(
            request,
            {"success": False, "error": "invalid_state", "errorMessage": "Invalid or expired authorization state."},
            error_class="bad_request",
        )

    if state_record.get("ownerType") == "agent":
        # Edit access to the agent may have been revoked since the sign-in started.
        try:
            await _require_mcp_agent_edit_access(state_record["userId"], request)
        except HTTPException as e:
            # "No access" is a 403 or a 404; any other status (an outage behind the check) keeps its own class.
            return _callback_failure(request, {
                "success": False,
                "error": "agent_access_revoked",
                "errorMessage": "You can no longer edit this agent, so its sign-in wasn't saved.",
            }, e, error_class="forbidden" if e.status_code in (403, 404) else None)
        # Read before the code is spent: a role that cannot be read then fails the sign-in before the exchange.
        setter_is_admin = await credential_setter_is_admin(request)
    instance = await _get_org_instance(instance_id, config_service, org_id, initiated_by)
    if not instance:
        return _callback_failure(request, {
            "success": False,
            "error": "instance_not_found",
            "errorMessage": "This MCP server no longer exists. Please refresh and try again.",
        }, error_class="not_found")
    # A change of connection settings removes every sign-in for the old ones, so this one must not be saved after
    # it. A state from an older server records no target: the server as read here stands in.
    target = state_record.get("target") or _connection_target(instance)
    if _connection_target_changed(target, instance):
        return _server_changed(request)

    user_id = state_record["userId"]
    client_id = state_record["clientId"]
    is_dcr = bool(state_record.get("isDcr"))
    metadata_document = state_record.get("clientKind") == "cimd"

    try:
        client_secret = None if metadata_document else await _resolve_oauth_client_secret(
            config_service, instance_id, user_id, client_id, is_dcr,
        )
    except ValueError as e:
        return _callback_failure(request, {
            "success": False,
            "error": "client_config_changed",
            "errorMessage": (
                "The OAuth app configuration for this instance changed during authorization. "
                "Please try connecting again."
            ),
        }, e, error_class="conflict")

    try:
        tokens = await oauth_client_module.exchange_code_for_token(
            token_url=state_record["tokenUrl"],
            client_id=client_id,
            client_secret=client_secret,
            code=code,
            redirect_uri=state_record["redirectUri"],
            code_verifier=state_record.get("codeVerifier"),
            # The token URL may have come from the server's metadata.
            allow_private=MCPUrlPolicy.for_instance(instance).private_ok(state_record["tokenUrl"]),
            resource=state_record.get("resource"),
            auth_method=state_record.get("tokenEndpointAuthMethod"),
        )
    except oauth_client_module.MCPOAuthError as e:
        if e.rejected_client and is_dcr:
            # The next attempt registers a new client instead of failing the same way again.
            await mcp_token_refresh.retire_rejected_dcr_client(config_service, instance_id, user_id, client_id)
        elif e.rejected_client and metadata_document:
            await cimd.remember_refusal(config_service, state_record.get("authorizationServer") or "")
        return _callback_failure(request, {
            "success": False,
            "error": "token_exchange_failed",
            "errorMessage": (
                _MALFORMED_TOKEN_MESSAGE if isinstance(e, oauth_client_module.MCPMalformedTokenError)
                else _token_exchange_failure_message(e.error_code, registered_client=is_dcr or metadata_document)
            ),
        }, e, error_class=mcp_error_class(e))
    tokens = tokens.model_copy(update={"client_id": client_id})
    # Again: the settings may have changed, or the server been removed, while the code was exchanged.
    current = await _get_org_instance(instance_id, config_service, org_id, initiated_by)
    if not current or _connection_target_changed(target, current):
        return _server_changed(request)

    signed_in_for = state_record.get(FINGERPRINT_FIELD)
    if signed_in_for is not None and signed_in_for != await mcp_service.current_target_fingerprint(instance, config_service):
        return _callback_failure(request, {
            "success": False,
            "error": "target_changed",
            "errorMessage": "This MCP server was changed while you were signing in. Please try connecting again.",
        }, error_class="conflict")

    now_ms = get_epoch_timestamp_in_ms()
    record = {
        "instanceId": instance_id,
        "userId": user_id,
        "orgId": org_id,
        "authMode": MCPAuthMode.OAUTH.value,
        "isAuthenticated": True,
        "oauthTokens": tokens.model_dump(by_alias=True, mode="json"),
        "updatedAt": now_ms,
        "connectedAt": now_ms,
        FINGERPRINT_FIELD: signed_in_for or await mcp_service.current_target_fingerprint(instance, config_service),
    }
    if state_record.get("ownerType") == "agent":
        record["setByAdmin"] = setter_is_admin
    failure: ConfigStoreUnavailable | None = None
    try:
        saved = await legacy_records(config_service).save("mcp", org_id, instance_id, user_id, record, user_id=user_id)
    except ConfigStoreUnavailable as e:
        saved, failure = False, e
    if not saved:
        return _callback_failure(request, {
            "success": False,
            "error": "credentials_not_saved",
            "errorMessage": "Your sign-in couldn't be saved. Please try connecting again.",
        }, failure, error_class="unavailable")
    await step_up.clear_step_up_scopes(config_service, instance_id, user_id)

    from app.connectors.core.base.token_service.startup_service import startup_service

    refresh_service = startup_service.get_mcp_token_refresh_service()
    if refresh_service:
        await refresh_service.schedule_token_refresh(
            get_mcp_credentials_path(instance_id, user_id),
            tokens,
            **build_schedule_refresh_kwargs(org_id),
        )

    return {"success": True, "instanceId": instance_id}


def _refresh_refusal(error: mcp_token_refresh.MCPTokenRefreshError) -> str:
    """What the caller is told when their sign-in to a server cannot be renewed."""
    if error.refresh_reason == "lock_contention":
        return "The sign-in to this MCP server is being renewed. Try again in a moment."
    if error.refresh_reason == "no_credential":
        return "You aren't signed in to this MCP server. Sign in to it first."
    if error.refresh_reason == "config_missing":
        return "This MCP server has no OAuth app set up. Ask an administrator to set one up."
    return "This MCP server's sign-in can't be renewed. Sign in to it again."


@router.post(
    "/instances/{instance_id}/oauth/refresh",
    dependencies=[Depends(require_scopes(OAuthScopes.MCP_WRITE))],
)
async def refresh_oauth_token(request: Request, instance_id: str) -> dict[str, Any]:
    config_service = _get_config_service(request)
    user_context = _get_user_context(request)
    user_id = user_context["user_id"]

    if not await _get_org_instance(instance_id, config_service, user_context["org_id"], user_context["user_id"]):
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="MCP server instance not found.")

    try:
        await mcp_token_refresh.refresh_credential_record(
            instance_id, user_id, config_service, org_id=current_org_id()
        )
    except mcp_token_refresh.MCPTokenRefreshError as e:
        # Covers "no credential record", "no refresh token", "no tokenUrl", and "no
        # resolvable OAuth client" — all mean the caller must re-authenticate or an admin
        # must configure OAuth, not that the token endpoint itself rejected anything.
        # The error's own text names the credential's storage path: for the logs only.
        raise HTTPException(status_code=HttpStatusCode.BAD_REQUEST.value, detail=_refresh_refusal(e)) from e
    except oauth_client_module.MCPRefreshTokenInvalidError as e:
        # The shared refresh counts the rejection toward signing the credential out (token_refresh).
        # Both `MCPRefreshTokenInvalidError` and `MCPOAuthError` embed the token endpoint's
        # raw response body (see `oauth_client._post_token_request`): kept off the line.
        # Not 401: that means the caller's own PipesHub session ended, and the app signs them out.
        raise _hand_over_mcp_failure(
            request, e, status=HttpStatusCode.CONFLICT.value,
            detail="The refresh token was rejected by the OAuth provider. Please reconnect this MCP server.",
            reason=classify_mcp_failure(e).value,
        ) from e
    except oauth_client_module.MCPOAuthError as e:
        reason = classify_mcp_failure(e)
        if reason is MCPFailureReason.BLOCKED:
            raise _refused_by_policy(request, e, reason=reason.value, sign_in=True) from e
        raise _hand_over_mcp_failure(
            request, e, status=HttpStatusCode.BAD_GATEWAY.value,
            detail="Failed to refresh the OAuth token. Please try again or reconnect this MCP server.",
            reason=reason.value, coded=True,
        ) from e

    return {"success": True}


@router.get(
    "/instances/{instance_id}/oauth-config",
    dependencies=[Depends(require_scopes(OAuthScopes.MCP_READ))],
)
async def get_oauth_config(request: Request, instance_id: str) -> dict[str, Any]:
    config_service = _get_config_service(request)
    user_context = _get_user_context(request)
    instance = await _get_org_instance(instance_id, config_service, user_context["org_id"], user_context["user_id"])
    if not instance:
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="MCP server instance not found.")
    await _require_manage_access(instance, user_context, request, config_service, "view the OAuth app of")

    config = await config_service.get_config(get_mcp_oauth_client_config_path(instance_id), default=None)
    is_own = isinstance(config, dict)
    if not isinstance(config, dict):
        owner_svc = await resolve_instance_owner_config_service(instance_id, config_service)
        if owner_svc is not None and owner_svc is not config_service:
            config = await owner_svc.get_config(get_mcp_oauth_client_config_path(instance_id), default=None)
    redirect_uri = await _displayed_redirect_uri(config_service)
    if not isinstance(config, dict):
        return {"configured": False, "redirectUri": redirect_uri}

    if is_own and can_reveal_secrets(request):
        return {
            "configured": True,
            "clientId": config.get("clientId"),
            "clientSecret": config.get("clientSecret"),
        }

    return {
        "configured": True,
        "clientId": _mask_secret(config.get("clientId")),
        "clientSecret": _mask_secret(config.get("clientSecret")),
        "redirectUri": redirect_uri,
    }


def _mask_secret(value: Optional[str]) -> Optional[str]:
    if not value:
        return value
    if len(value) <= 8:
        return "•" * len(value)
    return f"{value[:4]}{'•' * 8}{value[-4:]}"


@router.put(
    "/instances/{instance_id}/oauth-config",
    # An OAuth app holds a client secret, so setting one takes an interactive session.
    dependencies=[Depends(require_interactive_session), Depends(require_scopes(OAuthScopes.MCP_WRITE))],
)
async def update_oauth_config(
    request: Request,
    instance_id: str,
    payload: OAuthClientConfigRequest,
) -> dict[str, Any]:
    config_service = _get_config_service(request)
    user_context = _get_user_context(request)
    instance = await _get_org_instance(instance_id, config_service, user_context["org_id"], user_context["user_id"])
    if not instance:
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="MCP server instance not found.")
    await _require_manage_access(instance, user_context, request, config_service, "configure the OAuth app of")

    record = {
        "instanceId": instance_id,
        "clientId": payload.client_id,
        "clientSecret": payload.client_secret,
        "updatedAt": get_epoch_timestamp_in_ms(),
    }
    success = await _save_record(config_service, get_mcp_oauth_client_config_path(instance_id), record)
    if not success:
        raise HTTPException(status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail="Failed to save OAuth client configuration.")
    return {"success": True}


# ============================================================================
# Discovery / consumption
# ============================================================================


_REAUTH_REQUIRED = "Authentication with this MCP server has expired. Reconnect it to continue."
_SIGN_IN_RENEWAL_UNAVAILABLE = (
    "The sign-in couldn't be renewed because this server's sign-in provider is down or busy. Try again in a few minutes."
)
# No token can fix this one: only whoever can edit the instance (an administrator, or a personal
# server's owner) choosing the auth mode the server needs.
_SIGN_IN_WITHOUT_AUTH = "This server asks for a sign-in, but it's set to No authentication."


def _failure_reason(instance: dict[str, Any], error: Exception) -> MCPFailureReason:
    """`classify_mcp_failure`, except for a server set to No authentication that answers 403
    `insufficient_scope`: with a sign-in, a new one can't fix that refusal, but here nothing is
    signed in, so only an auth mode that signs in can carry the scope it wants."""
    reason = classify_mcp_failure(error)
    if (
        reason is MCPFailureReason.UNREACHABLE and instance.get("authMode") == MCPAuthMode.NONE.value
        and insufficient_scope(error) is not None
    ):
        return MCPFailureReason.NEEDS_PERMISSION
    return reason


def _asks_for_sign_in_without_auth(instance: dict[str, Any], error: Exception) -> bool:
    return instance.get("authMode") == MCPAuthMode.NONE.value and _failure_reason(instance, error) in SIGN_IN_FAILURES


# Errors whose text never names the server's address. Exact types: a subclass can name it
# (`ProxyNameRefusedError` names the host).
_ADDRESS_FREE_ERRORS = (MCPInsufficientScopeError, MCPUrlBlockedError)


def _connection_error_text(
    error: Exception, *, is_admin: bool, shows_address: bool, mask: Callable[[str], str],
) -> str:
    """A STDIO server's stderr is what an administrator needs to fix a broken instance, but
    it can echo environment values, so nobody else gets it. A personal server can't be STDIO,
    so its owner has no stderr to miss.

    The error's own text can name the server's address, path included, and a path can carry a
    key. A member is not shown an org server's address (`_ADMIN_ONLY_CONNECTION_FIELDS`), so
    without `shows_address` the text says only what went wrong. `mask` runs only on the server's
    text: a short saved credential would otherwise be masked inside our own fixed wording."""
    if isinstance(error, MCPConnectionError) and is_admin:
        return mask(error.detail)
    if shows_address or type(error) in _ADDRESS_FREE_ERRORS:
        return mask(str(error))
    if isinstance(error, MCPHttpStatusError):
        return f"The MCP server answered HTTP {error.status_code}. An administrator can see the details."
    return "The MCP server couldn't be reached. An administrator can see the details."


class _ListingDiscovery:
    """One listing's tool discovery: `LISTING_DISCOVERY_CONCURRENCY` servers at a time, each for
    at most `LISTING_DISCOVERY_BUDGET_SECONDS`, all within `LISTING_DISCOVERY_DEADLINE_SECONDS`, or
    within `deadline_seconds` when the caller waits for less."""

    def __init__(self, deadline_seconds: Optional[float] = None) -> None:
        self._slots = asyncio.Semaphore(LISTING_DISCOVERY_CONCURRENCY)
        # By the task that holds a slot: its discovery, given up on, that still closes its connection.
        self._closing: dict[Optional[asyncio.Task[Any]], asyncio.Task[Any]] = {}
        self.limit_seconds = deadline_seconds or LISTING_DISCOVERY_DEADLINE_SECONDS
        self._deadline = asyncio.get_running_loop().time() + self.limit_seconds
        # Half of a short wait is enough to start a server: at 1 s, the whole second would never be left.
        self._min_seconds = min(LISTING_DISCOVERY_MIN_SECONDS, deadline_seconds / 2) if deadline_seconds else LISTING_DISCOVERY_MIN_SECONDS

    @asynccontextmanager
    async def slot(self) -> AsyncIterator[float]:
        """Held while one server is discovered, and until a discovery given up on (`within`) has closed its connection;
        yields the seconds it may take, 0 when too little is left before the deadline."""
        try:
            async with asyncio.timeout_at(self._deadline):
                await self._slots.acquire()
        except TimeoutError:
            yield 0
            return
        try:
            remaining = self._deadline - asyncio.get_running_loop().time()
            yield min(LISTING_DISCOVERY_BUDGET_SECONDS, remaining) if remaining >= self._min_seconds else 0
        finally:
            closing = self._closing.pop(asyncio.current_task(), None)
            if closing is None:
                self._slots.release()
            else:
                closing.add_done_callback(lambda _: self._slots.release())

    async def within[T](self, discovery: Coroutine[Any, Any, T], seconds: float) -> T:
        """``discovery``'s answer, or ``asyncio.TimeoutError`` once ``seconds`` are over. Unlike ``asyncio.wait_for`` it
        does not wait for a cancelled discovery to close its connection, which a server that hangs can hold up: that
        goes on in the background, and keeps the slot."""
        task = spawn_in_request(discovery)
        try:
            await asyncio.wait({task}, timeout=seconds)
            if task.done():
                return task.result()
            raise asyncio.TimeoutError
        finally:
            if not task.done():
                _given_up.add(task)
                task.add_done_callback(_forget)
                self._closing[asyncio.current_task()] = task
                task.cancel()


def _discovery_error(error: BaseException) -> str:
    """A runner's (P5.10) or the hub's (P2.8) typed refusal by its reason code, anything else as the client reported it."""
    refused = typed_refusal(error)
    if refused is None:
        return str(error)
    owner = "MCP runner" if isinstance(refused, MCPRunnerRefused) else "MCP hub"
    return f"{owner} refused: {refused.reason_code}"


async def _listed_tools(config_service: ConfigurationService, instance_id: str, tools: list[Any]) -> list[dict[str, Any]]:
    """The tools as the builder shows them: with `MCP_HUB` on, each one's approval where the build's admission policy
    has one to show (D-MCP-5), so a tool it holds is not offered as attachable."""
    from app.harness.mcp_hub.tool_admission import mcp_tool_admission

    listed = [t.model_dump(by_alias=True) for t in tools]
    if hub_enabled():
        admission = mcp_tool_admission()
        if await admission.requires_admin_approval(current_org_id(), config_service):
            standing = await admission.standing(config_service, instance_id, tools)
            if standing is not None:
                for entry, approval in zip(listed, standing, strict=True):
                    entry["approval"] = approval
    return listed


def _report_listing_timeout(entry: dict[str, Any], limit_seconds: float, *, cut_by_deadline: bool) -> None:
    entry["toolsTimedOut"] = True
    entry["toolsErrorCode"] = "timeout"
    entry["toolsError"] = (
        f"Listing every server's tools is limited to {limit_seconds:g} seconds, "
        "and this server's tools weren't listed in time. "
        if cut_by_deadline else
        f"The server took longer than {LISTING_DISCOVERY_BUDGET_SECONDS:g} seconds to list its tools. "
    ) + "Chats still wait for it up to its own timeout."


def _log_listing_failure(instance: dict[str, Any], e: BaseException, reason: MCPFailureReason) -> None:
    """One server the listing couldn't list. A server that only wants a sign-in is a user's state, not a
    degraded upstream, and the listing is reopened often: INFO."""
    log_discover_end(
        logger, instance["_id"], e, source="listing", mcp_reason=reason.value,
        level=logging.INFO if reason in SIGN_IN_FAILURES else None,
    )


# Discoveries given up on that still close their connection; held here so they are not collected meanwhile.
_given_up: set[asyncio.Task[Any]] = set()


def _forget(task: asyncio.Task[Any]) -> None:
    _given_up.discard(task)
    if not task.cancelled():
        task.exception()  # read, or asyncio reports it as never retrieved


async def _discover_listing_tools(
    entry: dict[str, Any],
    instance: dict[str, Any],
    effective_auth: dict[str, Any],
    owner_id: str,
    config_service: ConfigurationService,
    discovery: _ListingDiscovery,
    *,
    is_admin: bool,
    namespace: Optional[str],
) -> None:
    """Fill `entry`'s tools, or the reason there are none. The tool cache answers first,
    without taking one of the listing's discovery slots; a live discovery is remembered."""
    credential_owner = mcp_service.credential_owner_id(instance, owner_id)
    try:
        cached = await cached_tools_for_owner(instance, effective_auth, credential_owner, config_service, namespace=namespace)
    except Exception as e:
        error_class.log_failure(logger, "mcp.route.failed", e, op="read_tool_cache", mcp_server_id=instance["_id"])
        cached = None
    if cached is not None:
        tools, discovered_at = cached
        entry["tools"] = await _listed_tools(config_service, instance["_id"], tools)
        entry["toolsCachedAt"] = int(discovered_at * 1000)
        return
    async with discovery.slot() as budget:
        if budget <= 0:
            _report_listing_timeout(entry, discovery.limit_seconds, cut_by_deadline=True)
            log_discover_end(logger, instance["_id"], None, source="listing", reason="listing_deadline")
            return
        try:
            tools, _ = await discovery.within(
                discover_tools_for_owner(instance, effective_auth, credential_owner, config_service, namespace=namespace),
                budget,
            )
            entry["tools"] = await _listed_tools(config_service, instance["_id"], tools)
        except asyncio.TimeoutError as e:
            _report_listing_timeout(entry, discovery.limit_seconds, cut_by_deadline=budget < LISTING_DISCOVERY_BUDGET_SECONDS)
            _log_listing_failure(instance, e, MCPFailureReason.TIMEOUT)
        except (MCPRunnerRefused, MCPHubRefused) as e:
            # The runner or the hub logged its typed refusal once; the entry names its reason code.
            entry["toolsErrorCode"] = "refused"
            entry["toolsError"] = _discovery_error(e)
        except MCPConnectionError as e:
            reason = _failure_reason(instance, e)
            entry["toolsErrorCode"] = reason.value
            entry["toolsError"] = (
                _SIGN_IN_WITHOUT_AUTH if _asks_for_sign_in_without_auth(instance, e)
                else _connection_error_text(
                    e,
                    is_admin=is_admin,
                    shows_address=mcp_service.is_personal(instance),
                    mask=lambda text: mask_sent_credentials(text, instance.get("authMode", ""), effective_auth),
                )
            )
            _log_listing_failure(instance, e, reason)
        except (mcp_token_refresh.MCPTokenRefreshError, oauth_client_module.MCPOAuthError) as e:
            reason = classify_mcp_failure(e)
            entry["toolsErrorCode"] = reason.value
            entry["toolsError"] = _REAUTH_REQUIRED if reason in SIGN_IN_FAILURES else _SIGN_IN_RENEWAL_UNAVAILABLE
            _log_listing_failure(instance, e, reason)
        except Exception as e:
            entry["toolsErrorCode"] = "error"
            entry["toolsError"] = "Failed to discover tools."
            _log_listing_failure(instance, e, MCPFailureReason.ERROR)


async def _build_mcp_instance_entry(
    instance: dict[str, Any],
    owner_id: str,
    config_service: ConfigurationService,
    include_tools: bool,
    *,
    is_admin: bool = False,
    namespace: Optional[str] = None,
    discovery: Optional[_ListingDiscovery] = None,
) -> dict[str, Any]:
    """Merge one instance's metadata with `owner_id`'s auth status (+ live tools).

    `owner_id` is opaque — a plain user for `/my-mcp-servers`, or an agentKey for the
    service-account path `/agents/{agent_key}` (`_resolve_effective_user_auth` already
    treats both the same way). Shared so the two routes can't drift.

    Only administrators see how an org server is reached; a personal server is listed only to
    its owner, who sees all of it. `discovery` is the listing's shared limit on tool discovery.
    """
    scope = mcp_service.instance_scope(instance)
    visible = instance if is_admin or scope == mcp_service.SCOPE_PERSONAL else _without_connection_details(instance)
    entry = {**visible, "scope": scope}
    owner_svc = await resolve_instance_owner_config_service(instance["_id"], config_service) or config_service
    entry["hasOAuthClientConfig"] = bool(
        await owner_svc.get_config(get_mcp_oauth_client_config_path(instance["_id"]), default=None)
    )
    effective_auth = await _resolve_effective_user_auth(instance, owner_id, config_service)
    entry["isAuthenticated"] = bool(effective_auth is not None and (
        effective_auth == {} or effective_auth.get("isAuthenticated")
    ))
    record = effective_auth if isinstance(effective_auth, dict) else {}
    # Why the provider signed this credential out, so the list says "Reconnect" rather than "Connect".
    deauth_reason = record.get("deauthReason")
    entry["deauthReason"] = deauth_reason if isinstance(deauth_reason, str) and not entry["isAuthenticated"] else None
    entry["disabledReason"] = stdio_policy.instance_disabled_reason(instance)
    # When the sign-in was made, so a client that started another can tell it went through.
    connected_at = effective_auth.get("connectedAt") if isinstance(effective_auth, dict) else None
    entry["connectedAt"] = connected_at if isinstance(connected_at, int) else None
    entry["tools"] = []
    entry["toolsError"] = None
    # Machine-readable reason behind `toolsError`, so the UI shows the right state and action
    # (Reconnect for an expired sign-in, "can't reach" for a server error) without parsing text.
    entry["toolsErrorCode"] = None
    entry["toolsTimedOut"] = False
    # When the tools shown were discovered, if they came from the tool cache (epoch ms).
    entry["toolsCachedAt"] = None

    # The provider refused to renew this sign-in, or the server refused its stored token: the cached
    # tools would only hide that.
    if entry["deauthReason"] or (entry["isAuthenticated"] and (
        record.get(mcp_token_refresh.REJECTIONS_FIELD)
        or await credential_was_refused(config_service, instance, owner_id, record)
    )):
        entry["toolsErrorCode"] = MCPFailureReason.AUTH_EXPIRED.value
        entry["toolsError"] = _REAUTH_REQUIRED
    elif include_tools and entry["isAuthenticated"]:
        await _discover_listing_tools(
            entry, instance, effective_auth or {}, owner_id, config_service, discovery or _ListingDiscovery(),
            is_admin=is_admin, namespace=namespace,
        )
    return entry


@router.get("/my-mcp-servers", dependencies=[Depends(require_scopes(OAuthScopes.MCP_READ))])
async def get_my_mcp_servers(
    request: Request,
    include_tools: bool = Query(default=True, alias="includeTools"),
    tools_within: Annotated[Optional[float], Query(alias="toolsWithin", ge=1, le=LISTING_DISCOVERY_DEADLINE_SECONDS)] = None,
) -> dict[str, Any]:
    """`toolsWithin`: seconds the whole listing may spend on servers whose tools aren't cached, for a caller that can't wait for all."""
    config_service = _get_config_service(request)
    user_context = _get_user_context(request)
    user_id = user_context["user_id"]

    instances = await _visible_instances(config_service, current_org_id(), user_context["user_id"])
    is_admin = await _check_user_is_admin(user_id, request, config_service)
    # The names chat uses for these same instances (see `get_authenticated_mcp_servers`), so a
    # tool picked here names exactly one instance.
    namespaces = assign_namespaces(instances)
    discovery = _ListingDiscovery(tools_within)
    entries = await asyncio.gather(*[
        _build_mcp_instance_entry(
            i, user_id, config_service, include_tools, is_admin=is_admin, namespace=namespaces[i["_id"]],
            discovery=discovery,
        )
        for i in instances
    ])
    # The browser cannot read these deployment flags; the admin's page shows tool approval and the runner editor from them.
    # The hub's harness default follows the org's harness (ADR-OPS-08), so an org with it off reads what an install
    # with the switch off answers, even where an admin turned tool approval on while it was on.
    from app.harness.mcp_hub.tool_admission import requires_admin_approval
    from app.services.featureflag.platform_settings import is_agent_harness_on

    hub = hub_enabled(harness=await is_agent_harness_on(config_service))
    return {
        "instances": list(entries), "mcpHub": hub, "mcpStdioRunners": runners_enabled(),
        # D-MCP-5: whether a harness run uses only the tools an admin approved (an edition's setting; never in OSS).
        "mcpToolApproval": hub and await requires_admin_approval(current_org_id(), config_service),
    }


@router.get(
    "/instances/{instance_id}/tools",
    dependencies=[Depends(require_scopes(OAuthScopes.MCP_READ))],
)
async def get_instance_tools(request: Request, instance_id: str, *, cached: bool = False) -> dict[str, Any]:
    """The instance's tools for this caller, live. `cached`: the tool cache's list when it has one
    (opening a server's panel), so only Refresh connects. `syncedAt`: when the list was read."""
    config_service = _get_config_service(request)
    user_context = _get_user_context(request)
    user_id = user_context["user_id"]

    instance = await _get_org_instance(instance_id, config_service, user_context["org_id"], user_context["user_id"])
    if not instance:
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="MCP server instance not found.")

    effective_auth = await await_or_503(_resolve_effective_user_auth(instance, user_id, config_service, raise_on_error=True))
    if effective_auth is None:
        raise HTTPException(status_code=HttpStatusCode.CONFLICT.value, detail="Not authenticated for this MCP server instance.")

    try:
        try:
            visible = await resolve_mcp_instances_with_inheritance(config_service, current_org_id(), user_id)
        except mcp_service.MCPInstancesUnavailable:
            # The listing only names the tools; the instance itself was read above.
            visible = []
        namespace = assign_namespaces(visible).get(instance_id)
        owner_id = mcp_service.credential_owner_id(instance, user_id)
        hit = (
            await cached_tools_for_owner(instance, effective_auth, owner_id, config_service, namespace=namespace)
            if cached else None
        )
        if hit is not None:
            cached_tools, discovered_at = hit
            return {
                "tools": await _listed_tools(config_service, instance_id, cached_tools),
                "syncedAt": int(discovered_at * 1000),
            }
        # Live (Refresh, or nothing cached), and what it finds replaces the cached tools.
        tools, _ = await discover_tools_for_owner(instance, effective_auth, owner_id, config_service, namespace=namespace)
    except (MCPRunnerRefused, MCPHubRefused) as e:
        # A typed refusal names its reason code; the runner or the hub logged it once.
        raise _hand_over_mcp_failure(
            request, e, status=HttpStatusCode.BAD_GATEWAY.value, detail=_discovery_error(e), reason="refused",
            error_class="forbidden", coded=True,
        ) from e
    except MCPConnectionError as e:
        reason = _failure_reason(instance, e)
        if reason in SIGN_IN_FAILURES:
            # 409, not 502: the gateway passes a 409's reason on, so the panel can say what fixes it.
            raise _hand_over_mcp_failure(
                request, e, status=HttpStatusCode.CONFLICT.value,
                detail=_SIGN_IN_WITHOUT_AUTH if _asks_for_sign_in_without_auth(instance, e) else _REAUTH_REQUIRED,
                reason=reason.value,
            ) from e
        if reason is MCPFailureReason.BLOCKED:
            raise _refused_by_policy(request, e, reason=reason.value) from e
        # A typed refusal names its reason code; anything else gets fixed text, never the exception's (#3819).
        detail = _discovery_error(e) if typed_refusal(e) is not None else action_failed("load this MCP server's tools")
        raise _hand_over_mcp_failure(
            request, e, status=HttpStatusCode.BAD_GATEWAY.value, detail=detail, reason=reason.value, coded=True,
        ) from e
    except (mcp_token_refresh.MCPTokenRefreshError, oauth_client_module.MCPOAuthError) as e:
        reason = classify_mcp_failure(e)
        if reason in SIGN_IN_FAILURES:
            raise _hand_over_mcp_failure(
                request, e, status=HttpStatusCode.CONFLICT.value, detail=_REAUTH_REQUIRED, reason=reason.value,
            ) from e
        if reason is MCPFailureReason.BLOCKED:
            raise _refused_by_policy(request, e, reason=reason.value, sign_in=True) from e
        raise _hand_over_mcp_failure(
            request, e, status=HttpStatusCode.BAD_GATEWAY.value, detail=action_failed("load this MCP server's tools"),
            reason=reason.value, coded=True,
        ) from e

    return {"tools": await _listed_tools(config_service, instance_id, tools), "syncedAt": get_epoch_timestamp_in_ms()}


# ============================================================================
# Agent-key (service-account) credentials
#
# Mirrors the per-user routes above, but the credential owner is `agent_key`
# instead of the caller's `user_id` — for service-account agents, which act with
# their own MCP credentials rather than the invoking user's. Reuses the agent
# permission helpers already used by `app.api.routes.toolsets`'s equivalent
# routes so both features share exactly one `can_edit` + `isServiceAccount` gate.
# ============================================================================


async def credential_setter_is_admin(request: Request) -> bool:
    from app.api.routes.toolsets import credential_setter_is_admin as setter_is_admin

    return await setter_is_admin(request, check=_check_user_is_admin)


async def _require_mcp_agent_edit_access(agent_key: str, request: Request) -> dict[str, Any]:
    from app.api.routes.toolsets import _require_agent_edit_access

    return await _require_agent_edit_access(
        agent_key, request, feature_name="MCP servers", settings_path="Workspace → MCP Servers",
    )


@router.get("/agents/{agent_key}", dependencies=[Depends(require_scopes(OAuthScopes.AGENT_READ))])
async def get_agent_mcp_servers(
    request: Request,
    agent_key: str,
    include_tools: bool = Query(default=True, alias="includeTools"),
) -> dict[str, Any]:
    """Org MCP server instances merged with `agent_key`'s auth status (+ live tools).

    Accessible to any user with view access to the agent (mirrors
    `toolsets.get_agent_toolsets`); the write endpoints below additionally
    require `can_edit` + `isServiceAccount` via `_require_mcp_agent_edit_access`.

    Listing tools connects with the agent's own credentials (and may refresh its tokens or
    start a local server), so only someone who can edit the agent gets them; a viewer gets
    the connection status alone.
    """
    from app.api.routes.toolsets import _resolve_agent_with_permission

    agent = await _resolve_agent_with_permission(agent_key, request)
    include_tools = include_tools and bool(agent.get("can_edit"))
    config_service = _get_config_service(request)
    user_context = _get_user_context(request)

    instances = await _visible_instances(config_service, current_org_id())
    is_admin = await _check_user_is_admin(user_context["user_id"], request, config_service)
    namespaces = assign_namespaces(instances)
    discovery = _ListingDiscovery()
    entries = await asyncio.gather(*[
        _build_mcp_instance_entry(
            i, agent_key, config_service, include_tools, is_admin=is_admin, namespace=namespaces[i["_id"]],
            discovery=discovery,
        )
        for i in instances
    ])
    return {"instances": list(entries)}


@router.post(
    "/agents/{agent_key}/instances/{instance_id}/authenticate",
    dependencies=[Depends(require_scopes(OAuthScopes.AGENT_WRITE))],
)
async def authenticate_agent_instance(
    request: Request,
    agent_key: str,
    instance_id: str,
    payload: AuthenticateRequest,
) -> dict[str, Any]:
    """Save agent (service-account) credentials for a non-OAuth MCP server instance."""
    await _require_mcp_agent_edit_access(agent_key, request)
    config_service = _get_config_service(request)
    user_context = _get_user_context(request)
    org_id = user_context["org_id"]

    instance = await _get_org_instance(instance_id, config_service, user_context["org_id"])
    if not instance:
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="MCP server instance not found.")

    _assert_non_oauth_auth_mode(instance)
    if mcp_service.uses_shared_credential(instance):
        raise _bad_request(
            "This instance uses a shared admin credential; agents use it automatically and cannot store their own."
        )
    record = _build_credential_record(instance, payload, agent_key, org_id)
    record["agentKey"] = agent_key
    record[FINGERPRINT_FIELD] = await mcp_service.current_target_fingerprint(instance, config_service)
    record["setByAdmin"] = await credential_setter_is_admin(request)

    success = await legacy_records(config_service).save(
        "mcp", org_id, instance_id, agent_key, record, user_id=user_context["user_id"]
    )
    if not success:
        raise HTTPException(status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail="Failed to save agent credentials.")
    return {"success": True, "isAuthenticated": True}


@router.put(
    "/agents/{agent_key}/instances/{instance_id}/credentials",
    dependencies=[Depends(require_scopes(OAuthScopes.AGENT_WRITE))],
)
async def update_agent_instance_credentials(
    request: Request,
    agent_key: str,
    instance_id: str,
    payload: AuthenticateRequest,
) -> dict[str, Any]:
    # Reuses the exact same guard + record-building as authenticate (same convention
    # as the per-user `update_credentials` -> `authenticate_instance` delegation above).
    return await authenticate_agent_instance(request, agent_key, instance_id, payload)


@router.delete(
    "/agents/{agent_key}/instances/{instance_id}/credentials",
    dependencies=[Depends(require_scopes(OAuthScopes.AGENT_WRITE))],
)
async def remove_agent_instance_credentials(request: Request, agent_key: str, instance_id: str) -> dict[str, Any]:
    await _require_mcp_agent_edit_access(agent_key, request)
    config_service = _get_config_service(request)
    user_context = _get_user_context(request)

    instance = await _get_org_instance(instance_id, config_service, user_context["org_id"])
    if not instance:
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="MCP server instance not found.")

    cred_path = get_mcp_credentials_path(instance_id, agent_key)
    await await_or_503(legacy_records(config_service).remove(
        "mcp", current_org_id(), instance_id, agent_key, user_id=user_context["user_id"]
    ))

    from app.connectors.core.base.token_service.startup_service import startup_service

    refresh_service = startup_service.get_mcp_token_refresh_service()
    if refresh_service:
        refresh_service.cancel_refresh_task(cred_path)

    return {"success": True}


@router.post(
    "/agents/{agent_key}/instances/{instance_id}/reauthenticate",
    dependencies=[Depends(require_scopes(OAuthScopes.AGENT_WRITE))],
)
async def reauthenticate_agent_instance(request: Request, agent_key: str, instance_id: str) -> dict[str, Any]:
    """Clear the agent's stored credentials/tokens for this instance, forcing re-auth."""
    await _require_mcp_agent_edit_access(agent_key, request)
    config_service = _get_config_service(request)
    user_context = _get_user_context(request)

    instance = await _get_org_instance(instance_id, config_service, user_context["org_id"])
    if not instance:
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="MCP server instance not found.")

    cred_path = get_mcp_credentials_path(instance_id, agent_key)
    await await_or_503(legacy_records(config_service).remove(
        "mcp", current_org_id(), instance_id, agent_key, user_id=user_context["user_id"]
    ))
    # See per-user reauthenticate_instance above — only the legacy per-owner DCR client is
    # this agent's alone to clear; the shared per-instance client must survive.
    await await_or_503(delete_config_or_raise(config_service, get_mcp_dcr_client_path(instance_id, agent_key)))

    from app.connectors.core.base.token_service.startup_service import startup_service

    refresh_service = startup_service.get_mcp_token_refresh_service()
    if refresh_service:
        refresh_service.cancel_refresh_task(cred_path)

    return {"success": True}


@router.get(
    "/agents/{agent_key}/instances/{instance_id}/oauth/authorize",
    dependencies=[Depends(require_scopes(OAuthScopes.AGENT_WRITE))],
)
async def get_agent_oauth_authorization_url(
    request: Request,
    agent_key: str,
    instance_id: str,
    base_url: Optional[str] = Query(default=None, alias="baseUrl"),
    *,
    desktop: Annotated[bool, Query()] = False,
) -> dict[str, Any]:
    """OAuth authorize for a service-account agent — the resulting state record's
    `userId` field carries `agent_key`, so `/oauth/callback` persists tokens at
    `/services/mcp/credentials/{instanceId}/{agent_key}`. `initiatedBy` still carries the
    real signed-in user (never `agent_key`) — they're the one whose browser session
    completes the callback.
    """
    await _require_mcp_agent_edit_access(agent_key, request)
    config_service = _get_config_service(request)
    user_context = _get_user_context(request)
    org_id, user_id = user_context["org_id"], user_context["user_id"]

    instance = await _get_org_instance(instance_id, config_service, user_context["org_id"])
    if not instance:
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="MCP server instance not found.")

    return await _build_oauth_authorization_url(
        config_service, instance, instance_id, agent_key, org_id, base_url,
        request=request, initiated_by=user_id, owner_type="agent", registry=_get_mcp_registry(request), desktop=desktop,
    )


# ============================================================================
# Tool approvals: a person's own rules for a server's tools (`app/agents/agent_loop/tool_approvals.py`)
#
# Rules are kept apart from the instance record, which an edit rebuilds. Tool names aren't
# checked against a listing: a server may add tools later.
# ============================================================================

_MAX_TOOL_RULES = 500
_MAX_TOOL_NAME_CHARS = 200


def _checked_tool_names(tools: dict[str, Any]) -> dict[str, Any]:
    if len(tools) > _MAX_TOOL_RULES:
        raise ValueError(f"At most {_MAX_TOOL_RULES} tools can have a rule.")
    for name in tools:
        if not name.strip() or len(name) > _MAX_TOOL_NAME_CHARS:
            raise ValueError(f"Tool names must be 1 to {_MAX_TOOL_NAME_CHARS} characters.")
    return tools


class ToolRulesBody(BaseModel):
    # Required: a save replaces every rule, so a body that names none by mistake must not clear them. `{}` does.
    tools: dict[str, Literal["allow", "ask", "block"]]

    _bounded = field_validator("tools")(_checked_tool_names)


async def _instance_for_tool_rules(request: Request, instance_id: str) -> tuple[dict[str, Any], dict[str, Any], ConfigurationService]:
    config_service = _get_config_service(request)
    user_context = _get_user_context(request)
    instance = await _get_org_instance(instance_id, config_service, user_context["org_id"], user_context["user_id"])
    if not instance:
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail="MCP server instance not found.")
    return instance, user_context, config_service


@router.get("/instances/{instance_id}/my-tool-rules", dependencies=[Depends(require_scopes(OAuthScopes.MCP_READ))])
async def get_my_tool_rules(request: Request, instance_id: str) -> dict[str, Any]:
    """The caller's own rules for the server's tools, used in all their chats."""
    _, user_context, config_service = await _instance_for_tool_rules(request, instance_id)
    rules = await tool_approvals.load_own_rules(config_service, user_id=user_context["user_id"], instance_id=instance_id)
    return {"tools": rules.tools}


@router.put("/instances/{instance_id}/my-tool-rules", dependencies=[Depends(require_scopes(OAuthScopes.MCP_WRITE))])
async def update_my_tool_rules(request: Request, instance_id: str, payload: ToolRulesBody) -> dict[str, Any]:
    _, user_context, config_service = await _instance_for_tool_rules(request, instance_id)
    if not await tool_approvals.save_own_rules(
        config_service, tool_approvals.ToolRules(tools=payload.tools), user_id=user_context["user_id"], instance_id=instance_id,
    ):
        raise HTTPException(status_code=HttpStatusCode.INTERNAL_SERVER_ERROR.value, detail="Failed to save the tool rules.")
    return {"tools": payload.tools}


# Shared with `mcp_hub.py` (P2.8), so both route modules use one admin gate and one way to read an instance and
# the caller's credential.
check_user_is_admin = _check_user_is_admin
get_config_service = _get_config_service
require_org_instance = _require_org_instance
get_user_context = _get_user_context
require_mcp_enabled = _require_mcp_enabled
resolve_effective_user_auth = _resolve_effective_user_auth
instance_config_model_from_dict = _instance_config_model_from_dict
credentials_to_discovery_dict = _credentials_to_discovery_dict
