"""Live tool discovery against a connected MCP server instance.

Namespaces every discovered tool as `mcp_{namespace}_{tool}` (see `naming.py`) so the agent
loop can distinguish MCP-sourced tools from native connector/toolset tools.
"""
import asyncio
import logging
from typing import TYPE_CHECKING, Any

from app.agents.mcp import step_up, tool_cache
from app.agents.mcp.client import (
    MCPClientManager,
    MCPConnectionError,
    ToolListing,
    discovery_timeout,
)
from app.agents.mcp.errors import (
    MCPConnectTimeoutError,
    MCPInsufficientScopeError,
    is_http_unauthorized,
)
from app.agents.mcp.models import (
    MCPAuthMode,
    MCPServerConfig,
    MCPToolInfo,
    MCPTransport,
)
from app.agents.mcp.naming import build_namespaced_tool_name, namespace_key
from app.agents.mcp.service import (
    credentials_to_discovery_dict,
    instance_config_from_dict,
    mask_sent_credentials,
)
from app.agents.mcp.stdio_policy import is_allowed_env_name
from app.agents.mcp.token_refresh import refresh_credential_record
from app.core.org_context import org_of
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from mcp.shared.exceptions import MCPError

if TYPE_CHECKING:
    from app.config.configuration_service import ConfigurationService
    from app.harness.mcp_runner.transport import RunnerTarget

logger = logging.getLogger(__name__)

DEFAULT_ENV_VAR_NAME = "API_TOKEN"

# When the server answered HTTP 401 to a stored API token or header. No refresh can renew those, so
# without this the listing keeps answering "Connected" from the tool cache until a reconnect.
REFUSED_AT_FIELD = "credentialRefusedAt"
_STORED_TOKEN_MODES = frozenset({MCPAuthMode.API_TOKEN.value, MCPAuthMode.HEADERS.value})


async def note_credential_refused(
    config_service: "ConfigurationService",
    instance: dict[str, Any],
    owner_id: str,
    auth: dict[str, Any],
    *,
    refused: bool,
) -> None:
    """Marks the stored API token or header `auth` as refused by the server, or clears the mark once it
    works again. Only the record that was sent: a token saved since (a new `connectedAt`) is left alone.
    Never raises."""
    if instance.get("authMode") not in _STORED_TOKEN_MODES or bool(auth.get(REFUSED_AT_FIELD)) == refused:
        return
    from app.harness.credentials.legacy_records import legacy_records

    records = legacy_records(config_service)
    org_id, instance_id = org_of(instance) or "", instance["_id"]
    try:
        record = await records.load("mcp", org_id, instance_id, owner_id)
        if not isinstance(record, dict) or record.get("connectedAt") != auth.get("connectedAt"):
            return
        if bool(record.get(REFUSED_AT_FIELD)) == refused:
            return
        # A new dict: the config cache holds the one get_config returned.
        kept = {key: value for key, value in record.items() if key != REFUSED_AT_FIELD}
        updated = {**kept, REFUSED_AT_FIELD: get_epoch_timestamp_in_ms()} if refused else kept
        await records.save("mcp", org_id, instance_id, owner_id, updated, narrowing=refused)
    except Exception as e:
        logger.warning(f"Couldn't record whether MCP server {instance.get('_id')} refused its stored credential: {e}")


def _allowed_stdio_env_names(config: MCPServerConfig) -> set[str]:
    # Instances saved before env-name validation may declare names like NODE_OPTIONS.
    declared = set(config.required_env or []) | set(config.optional_env or [])
    return {name for name in declared if is_allowed_env_name(name)}


def build_auth_env_and_headers(
    config: MCPServerConfig,
    credentials: dict[str, Any],
) -> tuple[dict[str, str], dict[str, str]]:
    """Resolve env vars (STDIO) / headers (SSE, streamable_http) from a credential record.

    Headers-mode parity: shared `headerName`/`headerValue` credentials are applied here
    (the reference PR only ever wired `apiToken`, silently ignoring HEADERS-mode instances
    during discovery).

    STDIO multi-env: credentials may carry an allowlisted `env` map (e.g. Slack needs both
    `SLACK_BOT_TOKEN` and `SLACK_TEAM_ID`). `apiToken` still maps to `required_env[0]` for
    single-token servers and as a fallback when the primary key is absent from `env`.
    """
    env: dict[str, str] = {}
    headers: dict[str, str] = {}

    if config.auth_mode == MCPAuthMode.NONE:
        return env, headers

    if config.auth_mode == MCPAuthMode.API_TOKEN:
        if config.transport == MCPTransport.STDIO:
            allowed = _allowed_stdio_env_names(config)
            cred_env = credentials.get("env") or {}
            if isinstance(cred_env, dict):
                for key, value in cred_env.items():
                    if key in allowed and value:
                        env[str(key)] = str(value)
            api_token = credentials.get("apiToken")
            if api_token:
                env_name = (config.required_env or [DEFAULT_ENV_VAR_NAME])[0]
                if is_allowed_env_name(env_name):
                    env.setdefault(env_name, api_token)
        else:
            api_token = credentials.get("apiToken")
            if api_token:
                headers["Authorization"] = f"Bearer {api_token}"

    elif config.auth_mode == MCPAuthMode.HEADERS:
        header_name = credentials.get("headerName") or config.header_name
        header_value = credentials.get("headerValue")
        if header_name and header_value:
            headers[header_name] = header_value

    elif config.auth_mode == MCPAuthMode.OAUTH:
        access_token = credentials.get("accessToken")
        if access_token:
            headers["Authorization"] = f"Bearer {access_token}"

    return env, headers


async def discover_tools(
    config: MCPServerConfig,
    credentials: dict[str, Any],
    timeout_seconds: float | None = None,
    *,
    namespace: str | None = None,
    runner: "RunnerTarget | None" = None,
) -> list[MCPToolInfo]:
    """Connect to `config`, list its tools, and return them namespaced for the agent loop.

    `namespace` defaults to the catalog type or instance name; a request loading two
    instances with the same one passes a disambiguated key (see `MCPToolProvider`).
    `timeout_seconds` defaults to the instance's discovery budget (`discovery_timeout`).

    Raises MCPConnectionError (including on timeout) — callers decide whether discovery
    failures are fatal (e.g. `includeTools=false` lets `/my-mcp-servers` skip this entirely).
    """
    listing = await discover_tool_listing(config, credentials, timeout_seconds, runner=runner)
    return tool_infos_from_listing(listing.tools, config, namespace)


async def discover_tool_listing(
    config: MCPServerConfig, credentials: dict[str, Any], timeout_seconds: float | None = None,
    *, runner: "RunnerTarget | None" = None,
) -> ToolListing:
    """`discover_tools` before namespacing, with the server's instructions and cache hints."""
    env, headers = build_auth_env_and_headers(config, credentials)
    # `runner` (P5.10): a STDIO server that runs in an MCP runner.
    manager = MCPClientManager(config, env=env, headers=headers, runner=runner)
    timeout_seconds = timeout_seconds or discovery_timeout(config)

    try:
        return await asyncio.wait_for(manager.fetch_tool_listing(), timeout=timeout_seconds)
    except MCPConnectTimeoutError:
        # Also a TimeoutError: the server's own connect timeout, which already says how long it waited.
        raise
    except asyncio.TimeoutError as e:
        raise MCPConnectionError(
            f"Timed out discovering tools for MCP instance {config.id} after {timeout_seconds:g}s"
        ) from e


def tool_infos_from_listing(
    raw_tools: list[Any], config: MCPServerConfig, namespace: str | None = None,
) -> list[MCPToolInfo]:
    """A server's `tools/list` result as namespaced `MCPToolInfo`s."""
    server_namespace = namespace or namespace_key(config.type_id, config.name)
    tools: list[MCPToolInfo] = []
    for tool in raw_tools:
        name = getattr(tool, "name", None)
        if name is None and isinstance(tool, dict):
            name = tool.get("name")
        if not name:
            continue

        description = getattr(tool, "description", None)
        if description is None and isinstance(tool, dict):
            description = tool.get("description")

        # mcp 1.x types name it `inputSchema`, 2.x `input_schema`.
        input_schema = getattr(tool, "inputSchema", None) or getattr(tool, "input_schema", None)
        if input_schema is None and isinstance(tool, dict):
            input_schema = tool.get("inputSchema")

        tools.append(
            MCPToolInfo(
                name=name,
                namespaced_name=build_namespaced_tool_name(server_namespace, name),
                description=description,
                input_schema=input_schema or {},
                annotations=_annotations_of(tool),
            )
        )
    return tools


def _annotations_of(tool: Any) -> dict[str, Any] | None:  # noqa: ANN401
    """A tool's annotations with protocol (camelCase) keys, from an SDK object or a dict."""
    annotations = tool.get("annotations") if isinstance(tool, dict) else getattr(tool, "annotations", None)
    if hasattr(annotations, "model_dump"):
        annotations = annotations.model_dump(by_alias=True, exclude_none=True)
    return annotations if isinstance(annotations, dict) and annotations else None


async def discover_tools_for_owner(
    instance: dict[str, Any],
    auth: dict[str, Any],
    owner_id: str,
    config_service: "ConfigurationService",
    *,
    timeout_seconds: float | None = None,
    namespace: str | None = None,
) -> tuple[list[MCPToolInfo], dict[str, Any]]:
    """`discover_tools` with `owner_id`'s stored credential. An OAuth server that answers
    HTTP 401 gets one token refresh and one retry, so an access token that expired before
    the background refresh ran doesn't hide every tool. Returns the tools and the auth
    record they were fetched with — the refreshed one when a refresh happened.

    What it finds is kept in the tool cache, for chats and later listings.
    """
    config = instance_config_from_dict(instance)
    listing, auth = await discover_listing_for_owner(instance, auth, owner_id, config_service, timeout_seconds=timeout_seconds)
    tools = tool_infos_from_listing(listing.tools, config, namespace)
    await tool_cache.write(
        config_service, instance=instance, config=config, owner_id=owner_id, auth=auth,
        catalog=tool_cache.catalog_from_tools(tools, listing.instructions),
        server_ttl_seconds=listing.ttl_seconds, public=listing.public,
    )
    return tools, auth


async def discover_listing_for_owner(
    instance: dict[str, Any],
    auth: dict[str, Any],
    owner_id: str,
    config_service: "ConfigurationService",
    *,
    timeout_seconds: float | None = None,
) -> tuple[ToolListing, dict[str, Any]]:
    """`discover_tools_for_owner` before namespacing, with the server's instructions and hints."""
    try:
        return await _discover_listing_for_owner(instance, auth, owner_id, config_service, timeout_seconds=timeout_seconds)
    except MCPConnectionError as exc:
        scopes = await step_up.remember_needed_scopes(config_service, instance, owner_id, exc)
        if not scopes:
            raise
        raise MCPInsufficientScopeError(
            f"This server needs more permission than your sign-in grants (scopes: {', '.join(scopes)}). "
            "Reconnect it to grant it.",
            scopes=scopes,
        ) from exc


async def _discover_listing_for_owner(
    instance: dict[str, Any],
    auth: dict[str, Any],
    owner_id: str,
    config_service: "ConfigurationService",
    *,
    timeout_seconds: float | None = None,
) -> tuple[ToolListing, dict[str, Any]]:
    # Lazy: the runner routing imports this module.
    from app.harness.mcp_runner.routing import stdio_target

    config = instance_config_from_dict(instance)
    auth_mode = instance.get("authMode", "")
    credentials = credentials_to_discovery_dict(auth_mode, auth)
    try:
        runner = await stdio_target(config, credentials, tenant=config.org_id, owner=owner_id)
        listing = await discover_tool_listing(config, credentials, timeout_seconds, runner=runner)
    except MCPConnectionError as exc:
        if auth_mode != MCPAuthMode.OAUTH.value or not is_http_unauthorized(exc):
            if is_http_unauthorized(exc):
                await note_credential_refused(config_service, instance, owner_id, auth, refused=True)
            raise
    else:
        await note_credential_refused(config_service, instance, owner_id, auth, refused=False)
        return listing, auth
    # DEBUG: the refresh's own `credential_refresh.end` says it happened, and how it went.
    logger.debug("The MCP server rejected discovery with HTTP 401; refreshing the token once", extra={"mcp_server_id": config.id})
    tokens = await refresh_credential_record(
        config.id, owner_id, config_service, stale_access_token=credentials.get("accessToken"), org_id=config.org_id,
    )
    refreshed = {**auth, "isAuthenticated": True, "oauthTokens": tokens.model_dump(by_alias=True, mode="json")}
    credentials = credentials_to_discovery_dict(auth_mode, refreshed)
    runner = await stdio_target(config, credentials, tenant=config.org_id, owner=owner_id)
    try:
        listing = await discover_tool_listing(config, credentials, timeout_seconds, runner=runner)
    except MCPConnectionError as exc:
        # Masked here: the caller holds only the record from before the refresh, not the token this retry sent.
        exc.args = (mask_sent_credentials(str(exc), auth_mode, refreshed), *exc.args[1:])
        exc.stderr_tail = mask_sent_credentials(exc.stderr_tail, auth_mode, refreshed)
        raise
    except MCPError as exc:
        # The server's own answer to `tools/list` can echo the token, and no caller can mask it either.
        message = mask_sent_credentials(exc.message, auth_mode, refreshed)
        exc.error = exc.error.model_copy(update={"message": message})
        exc.args = (exc.code, message, exc.data)
        raise
    return listing, refreshed


async def cached_tools_for_owner(
    instance: dict[str, Any],
    auth: dict[str, Any],
    owner_id: str,
    config_service: "ConfigurationService",
    *,
    namespace: str | None = None,
) -> tuple[list[MCPToolInfo], float] | None:
    """The tools the tool cache has for this sign-in, and when they were discovered (epoch
    seconds), or None on a miss."""
    config = instance_config_from_dict(instance)
    hit = await tool_cache.read(config_service, instance=instance, config=config, owner_id=owner_id, auth=auth)
    if hit is None:
        return None
    return tool_infos_from_listing(tool_cache.tool_listing(hit.catalog), config, namespace), hit.pointer.discovered_at
