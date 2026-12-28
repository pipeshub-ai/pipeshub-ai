"""Parsers and graph writers for agent attachments (models, toolsets, MCP
servers, knowledge, skills), moved verbatim out of `app/api/routes/agent.py`."""

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping
from logging import Logger
from typing import TYPE_CHECKING, Any

from app.agents.agent_purge import stores_agent_org_id
from app.agents.openapi import attachments as api_toolset_attachments
from app.agents.openapi.service import ApiToolsetError
from app.agents.openapi.store import ApiToolsetStore
from app.config.configuration_service import ConfigurationService
from app.config.constants.ai_models import (
    REASONING_EFFORT_VALUES,
    validate_reasoning_effort,
)
from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.core.base.data_store.graph_data_store import (
    GraphDataStore,
    ensure_written,
)
from app.connectors.core.registry.connector_builder import ConnectorScope
from app.connectors.sources.custom_source.model import (
    is_custom_source as is_custom_source_app,
)
from app.core.org_context import bound_org_id
from app.harness.tool_identity.settings import instance_tool_ids_enabled
from app.modules.agents.knowledge_scope import (
    UnreadableSourceLimitError,
    open_to_everyone,
    read_source_limit,
)
from app.modules.agents.service.errors import AgentError, InvalidRequestError
from app.modules.retrieval.selection_scope import max_selection_nodes
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.utils import error_class
from app.utils.error_class import error_text
from app.utils.logging_fields import log_event
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from app.utils.user_lookup import is_live_identity
from app.web.search import PROVIDERS as WEB_SEARCH_PROVIDERS

if TYPE_CHECKING:
    from app.connectors.core.base.data_store.data_store import TransactionStore

SPLIT_PATH_EXPECTED_PARTS = 2  # Expected parts when splitting path with "/" separator


_SUPPORTED_WEB_SEARCH_PROVIDERS = frozenset(WEB_SEARCH_PROVIDERS)


def _in_org(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """New agent nodes carry the request's org, so an org's agents can be found without walking their creators."""
    org_id = bound_org_id()
    return [{**node, "orgId": org_id} for node in nodes] if org_id and stores_agent_org_id() else nodes


def sa_forces_org_sharing() -> bool:
    """Whether service account agents are always forced to share with the org.
    The edition decides (`app.edition_services.sa_forces_org_sharing`).
    """
    from app import edition_services

    return edition_services.sa_forces_org_sharing()


def _validate_required_fields(
    data: dict[str, Any], required_fields: list[str], optional_fields: tuple[str, ...] = (),
) -> None:
    """The caller's text fields: each required one a non-blank string, each optional one a string or None. A value of
    another type is the caller's mistake (a 400), not a failure while the document is built."""
    for field in (*required_fields, *optional_fields):
        if data.get(field) is not None and not isinstance(data[field], str):
            raise InvalidRequestError(f"'{field}' must be text")
    for field in required_fields:
        if not data.get(field) or not data[field].strip():
            raise InvalidRequestError(f"'{field}' is required")


def _rollback_failed(logger: Logger, exc: BaseException) -> None:
    """Rolling back a failed save failed too; the save's own failure is the request's line."""
    error_class.log_failure(logger, "agent.route.failed", exc, op="rollback", include_error_text=False)


def _cleanup_failed(logger: Logger, exc: BaseException, **fields: object) -> None:
    """A best-effort tidy-up after a failed save failed too; the save's own failure is the request's line."""
    error_class.log_failure(logger, "agent.route.failed", exc, op="cleanup", include_error_text=False, **fields)


def _parse_models(raw_models: list[Any], logger: Logger) -> tuple[list[str], bool]:
    """Parse and validate model entries"""
    model_entries = []
    has_reasoning_model = False

    if not raw_models or not isinstance(raw_models, list):
        return model_entries, has_reasoning_model

    for model in raw_models:
        if isinstance(model, dict):
            model_key = model.get("modelKey")
            model_name = model.get("modelName", "")

            if model_key:
                entry = f"{model_key}_{model_name}" if model_name else model_key
                model_entries.append(entry)

                if model.get("isReasoning", False):
                    has_reasoning_model = True
        elif isinstance(model, str):
            model_entries.append(model)

    return model_entries, has_reasoning_model


def _parse_default_reasoning_effort(raw_value: object) -> str | None:
    """Validate the agent-level reasoning effort default.

    Returns ``None`` for an absent/blank value (no default configured — the
    per-request `reasoningEffort`, or DEFAULT_REASONING_EFFORT if neither is
    set, applies). Raises for any non-empty value outside the platform enum.
    """
    if raw_value is None:
        return None
    value = str(raw_value).strip()
    if not value:
        return None
    try:
        validate_reasoning_effort(value)
    except ValueError as exc:
        raise InvalidRequestError(
            f"Invalid defaultReasoningEffort '{value}'. "
            f"Must be one of: {', '.join(sorted(REASONING_EFFORT_VALUES))}."
        ) from exc
    return value


def _parse_web_search(raw_web_search: object) -> str | None:
    """Normalize the agent-level web-search attachment to a provider string.

    Accepts either:
    - a dict like {"provider": "serper", ...}
    - a provider string like "serper"

    Returns the sanitized provider (lowercase), or None if invalid/missing.
    """
    if not raw_web_search:
        return None

    provider = ""
    if isinstance(raw_web_search, dict):
        provider = str(raw_web_search.get("provider", "")).strip().lower()
    elif isinstance(raw_web_search, str):
        provider = raw_web_search.strip().lower()

    if not provider or provider not in _SUPPORTED_WEB_SEARCH_PROVIDERS:
        return None
    return provider


def _format_web_search_for_response(raw_web_search: object) -> dict[str, Any] | None:
    """Normalize webSearch payloads to an API-friendly object shape."""
    provider = _parse_web_search(raw_web_search)
    if not provider:
        return None

    formatted: dict[str, Any] = {"provider": provider}
    if isinstance(raw_web_search, dict):
        provider_key = str(raw_web_search.get("providerKey", "")).strip()
        provider_label = str(raw_web_search.get("providerLabel", "")).strip()
        if provider_key:
            formatted["providerKey"] = provider_key
        if provider_label:
            formatted["providerLabel"] = provider_label
    return formatted


def _parse_toolsets(raw_toolsets: list[Any]) -> dict[str, dict[str, Any]]:
    """Parse toolsets with their tools.

    The key of the returned dict is the toolset name (lowercase); with
    instance-scoped tool ids on (P2.2), a toolset bound to an instance is keyed
    by name and instance, so two instances of one type stay two toolsets.
    With it off, two instances of one type are refused, as for MCP servers.
    Each value carries the parsed fields: its ``name`` and optional instanceId.
    """
    toolsets_with_tools = {}
    per_instance = instance_tool_ids_enabled()

    if not raw_toolsets or not isinstance(raw_toolsets, list):
        return toolsets_with_tools

    for toolset_data in raw_toolsets:
        if not isinstance(toolset_data, dict):
            continue

        _validate_required_fields(toolset_data, [], ("name",))
        toolset_name = (toolset_data.get("name") or "").lower().strip()
        if not toolset_name:
            continue

        display_name = toolset_data.get("displayName", toolset_name.replace("_", " ").title())
        toolset_type = toolset_data.get("type", "app")
        tools_list = toolset_data.get("tools", [])
        # New field: admin-created instance UUID
        instance_id = toolset_data.get("instanceId", None)
        instance_name = toolset_data.get("instanceName", None)

        entry_key = f"{toolset_name}@{instance_id}" if per_instance and instance_id else toolset_name
        if entry_key not in toolsets_with_tools:
            toolsets_with_tools[entry_key] = {
                "name": toolset_name,
                "displayName": display_name,
                "type": toolset_type,
                "tools": [],
                "instanceId": instance_id,
                "instanceName": instance_name,
            }
        elif instance_id and toolsets_with_tools[entry_key].get("instanceId") not in (None, "", instance_id):
            # Keyed by type, the second instance's tools would run with the first one's credentials.
            raise InvalidRequestError(
                f"Cannot attach two instances of the same action ('{toolset_name}') to one agent."
            )
        elif instance_id and not toolsets_with_tools[entry_key].get("instanceId"):
            # Update instanceId if not yet set
            toolsets_with_tools[entry_key]["instanceId"] = instance_id
            toolsets_with_tools[entry_key]["instanceName"] = instance_name

        for tool in tools_list:
            if isinstance(tool, dict):
                tool_name = tool.get("name", "")
                if tool_name:
                    toolsets_with_tools[entry_key]["tools"].append({
                        "name": tool_name,
                        "fullName": tool.get("fullName", f"{toolset_name}.{tool_name}"),
                        "description": tool.get("description", "")
                    })

    return toolsets_with_tools


def _parse_knowledge_sources(raw_knowledge: list[Any]) -> dict[str, dict[str, Any]]:
    """Parse knowledge sources"""
    knowledge_sources = {}

    if not raw_knowledge or not isinstance(raw_knowledge, list):
        return knowledge_sources

    for knowledge_data in raw_knowledge:
        if not isinstance(knowledge_data, dict):
            continue

        _validate_required_fields(knowledge_data, [], ("connectorId",))
        connector_id = (knowledge_data.get("connectorId") or "").strip()
        if not connector_id:
            continue

        filters = knowledge_data.get("filters", {})
        try:
            # A limit that cannot be read is refused: saved as "no filters" it
            # would let the agent search the whole source.
            read_source_limit(filters)
        except UnreadableSourceLimitError as exc:
            raise InvalidRequestError(
                f"The filters of knowledge source '{connector_id}' cannot be read. "
                "Give recordGroups and records as lists of ids, or leave them out "
                "to use the whole source."
            ) from exc
        if isinstance(filters, str):
            filters = json.loads(filters) if filters.strip() else {}
        if not isinstance(filters, dict):
            filters = {}
        nodes = filters.get("nodes")
        if nodes is not None and not (
            isinstance(nodes, list)
            and all(isinstance(n, dict) and isinstance(n.get("id", ""), str) for n in nodes)
        ):
            raise InvalidRequestError(
                f"The filters of knowledge source '{connector_id}' cannot be read. "
                "Give nodes as a list of objects whose id is a string."
            )

        knowledge_sources[connector_id] = {
            "connectorId": connector_id,
            "filters": filters
        }

    return knowledge_sources


async def _refuse_limit_over_the_cap(
    knowledge_sources: dict[str, dict[str, Any]],
    graph_provider: IGraphDBProvider,
    org_id: str,
    logger: Logger,
) -> None:
    """Refuse to save sources limited to more nodes than one turn may search:
    every turn of such an agent would end in "too many records"."""
    limits = [read_source_limit(source.get("filters")) for source in knowledge_sources.values()]
    group_ids = [i for limit in limits for i in limit["recordGroups"]]
    record_ids = [i for limit in limits for i in limit["records"]]
    if not (group_ids or record_ids):
        return
    cap = max_selection_nodes()
    try:
        nodes = await graph_provider.get_selection_nodes(
            org_id, group_ids=group_ids, record_ids=record_ids, exact_record_ids=[], limit=cap,
        )
    except Exception as e:
        # The same cap is applied on every turn; a failed count must not block a save.
        error_class.log_failure(logger, "agent.route.failed", e, op="size_knowledge_limit", include_error_text=False)
        return
    if len(nodes["groups"]) + len(nodes["records"]) > cap:
        raise InvalidRequestError(
            f"The folders and items this agent is limited to hold more than {cap:,} records, "
            "too many to search at once. Limit it to fewer items, or use the whole source."
        )


async def _create_toolset_edges(
    agent_key: str,
    toolsets_with_tools: dict[str, dict[str, Any]],
    user_info: dict[str, Any],
    user_key: str,
    graph_provider: IGraphDBProvider,
    logger: Logger,
    transaction: str | None = None,
    written_toolset_keys: list[str] | None = None,
    written_tool_keys: list[str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Create toolset nodes and edges for agent using batch operations.

    The agent is linked to the toolsets last, once each has its tools, so nothing reading
    the agent sees a toolset half built. ``written_toolset_keys`` and ``written_tool_keys``,
    when given, receive each node key before any write starts, so a caller can remove
    whatever this left behind if it fails midway.
    """
    from app.agents.constants.toolset_constants import normalize_app_name

    created_toolsets = []
    failed_toolsets = []
    time = get_epoch_timestamp_in_ms()

    if not toolsets_with_tools:
        return created_toolsets, failed_toolsets

    # Prepare all toolset nodes
    toolset_nodes = []
    toolset_mapping = {}  # Map toolset_name to toolset_key

    for entry_key, toolset_data in toolsets_with_tools.items():
        toolset_name = toolset_data.get("name", entry_key)
        toolset_key = str(uuid.uuid4())
        if written_toolset_keys is not None:
            written_toolset_keys.append(toolset_key)
        display_name = toolset_data["displayName"]
        toolset_type = toolset_data["type"]
        tools_list = toolset_data["tools"]
        instance_id = toolset_data.get("instanceId")
        instance_name = toolset_data.get("instanceName")

        toolset_node = {
            "_key": toolset_key,
            "name": normalize_app_name(toolset_name),
            "displayName": display_name,
            "type": toolset_type,
            "userId": user_info["userId"],
            "createdBy": user_key,
            "createdAtTimestamp": time,
            "updatedAtTimestamp": time
        }

        # Store instanceId in ArangoDB when provided (admin-created instances)
        if instance_id:
            toolset_node["instanceId"] = instance_id
        if instance_name:
            toolset_node["instanceName"] = instance_name

        toolset_nodes.append(toolset_node)
        toolset_mapping[entry_key] = {
            "name": toolset_name,
            "key": toolset_key,
            "displayName": display_name,
            "tools": tools_list
        }

    # Batch create all toolset nodes
    result = await graph_provider.batch_upsert_nodes(
        _in_org(toolset_nodes), CollectionNames.AGENT_TOOLSETS.value, transaction=transaction
    )
    if not result:
        return created_toolsets, [{"name": "all", "error": "Failed to create toolset nodes"}]

    # Prepare all tool nodes and edges
    tool_nodes = []
    toolset_tool_edges = []
    tool_mapping = {}  # Map full_name to tool_key

    for toolset_info in toolset_mapping.values():
        toolset_name = toolset_info["name"]
        for tool_data in toolset_info["tools"]:
            tool_name = tool_data["name"]
            full_name = tool_data["fullName"]
            description = tool_data["description"]

            tool_key = str(uuid.uuid4())
            if written_tool_keys is not None:
                written_tool_keys.append(tool_key)

            tool_node = {
                "_key": tool_key,
                "name": tool_name,
                "fullName": full_name,
                "toolsetName": toolset_name,
                "description": description,
                "createdBy": user_key,
                "createdAtTimestamp": time,
                "updatedAtTimestamp": time
            }

            tool_nodes.append(tool_node)
            tool_mapping[full_name] = {
                "key": tool_key,
                "name": tool_name,
                "toolset": toolset_name
            }

            # Prepare toolset -> tool edge
            toolset_tool_edges.append({
                "_from": f"{CollectionNames.AGENT_TOOLSETS.value}/{toolset_info['key']}",
                "_to": f"{CollectionNames.AGENT_TOOLS.value}/{tool_key}",
                "createdAtTimestamp": time,
                "updatedAtTimestamp": time,
            })

    # Batch create all tool nodes. Must raise on failure: edge creation below points at
    # these node keys, and some graph providers create edges via MATCH/MERGE that succeeds
    # silently even when the referenced node was never created.
    if tool_nodes:
        result = await graph_provider.batch_upsert_nodes(
            _in_org(tool_nodes), CollectionNames.AGENT_TOOLS.value, transaction=transaction
        )
        if not result:
            raise RuntimeError("Failed to create tool nodes")

    # Batch create toolset -> tool edges. Re-raise for the same reason as above.
    if toolset_tool_edges:
        result = await graph_provider.batch_create_edges(
            toolset_tool_edges, CollectionNames.TOOLSET_HAS_TOOL.value, transaction=transaction
        )
        if not result:
            raise RuntimeError("Failed to link tools to their toolsets")

    agent_toolset_edges = [
        {
            "_from": f"{CollectionNames.AGENT_INSTANCES.value}/{agent_key}",
            "_to": f"{CollectionNames.AGENT_TOOLSETS.value}/{toolset_info['key']}",
            "createdAtTimestamp": time,
            "updatedAtTimestamp": time,
        }
        for toolset_info in toolset_mapping.values()
    ]

    # Batch create agent -> toolset edges. Re-raise — mirrors `_create_mcp_server_edges`,
    # since every caller already wraps this in a transaction rollback or an HTTPException.
    result = await graph_provider.batch_create_edges(
        agent_toolset_edges, CollectionNames.AGENT_HAS_TOOLSET.value, transaction=transaction
    )
    if not result:
        raise RuntimeError("Failed to link toolsets to the agent")

    # Build response with created toolsets and tools
    for toolset_info in toolset_mapping.values():
        toolset_name = toolset_info["name"]
        created_tools = []
        for tool_data in toolset_info["tools"]:
            full_name = tool_data["fullName"]
            if full_name in tool_mapping:
                created_tools.append({
                    "name": tool_mapping[full_name]["name"],
                    "fullName": full_name,
                    "key": tool_mapping[full_name]["key"]
                })

        created_toolsets.append({
            "name": toolset_name,
            "displayName": toolset_info["displayName"],
            "key": toolset_info["key"],
            "tools": created_tools
        })

    return created_toolsets, failed_toolsets


# Far above any real attachment; without them a request could write thousands of nodes.
MAX_MCP_SERVERS_PER_AGENT = 50
MAX_TOOLS_PER_MCP_SERVER = 500
_MAX_MCP_TOOL_NAME_CHARS = 200
_MAX_MCP_TOOL_FULL_NAME_CHARS = 300
_MAX_MCP_TOOL_DESCRIPTION_CHARS = 2000
_MAX_MCP_DISPLAY_NAME_CHARS = 200


def _has_control_chars(text: str) -> bool:
    return any(ord(char) < 32 or ord(char) == 127 for char in text)


def _parse_mcp_servers(raw_mcp_servers: list[Any]) -> dict[str, dict[str, Any]]:
    """Parse attached MCP server references with their tools.

    Unlike `_parse_toolsets` (keyed by name — built-in toolset types have a
    single instance system-wide), MCP servers are keyed by `instanceId`: an
    agent can attach several distinct instances, but never two instances of
    the same `typeId` — that's enforced here so `mcp_{server_type}_{tool}`
    tool names stay unique at chat time (see `get_authenticated_mcp_servers`
    in `app/agents/mcp/service.py`).

    `allTools` attaches whatever the server offers at chat time, tools it adds later
    included; `tools` is then only the snapshot the builder shows. Without it the agent
    gets exactly `tools`, so an empty list would silently give it nothing.
    """
    from app.agents.mcp.naming import build_namespaced_tool_name, namespace_key

    mcp_servers_with_tools: dict[str, dict[str, Any]] = {}
    seen_type_ids: dict[str, str] = {}

    if not raw_mcp_servers or not isinstance(raw_mcp_servers, list):
        return mcp_servers_with_tools

    for mcp_data in raw_mcp_servers:
        if not isinstance(mcp_data, dict):
            continue

        instance_id = str(mcp_data.get("instanceId", "")).strip()
        if not instance_id:
            continue

        name = str(mcp_data.get("name", "")).strip()
        if not name:
            continue

        type_id = mcp_data.get("typeId") or None
        if type_id and not instance_tool_ids_enabled():
            existing_instance_id = seen_type_ids.get(type_id)
            if existing_instance_id and existing_instance_id != instance_id:
                raise InvalidRequestError(
                    f"Cannot attach two MCP server instances of the same type ('{type_id}') to one agent."
                )
            seen_type_ids[type_id] = instance_id

        display_name = str(mcp_data.get("displayName") or name.replace("_", " ").title())[:_MAX_MCP_DISPLAY_NAME_CHARS]
        tools_list = mcp_data.get("tools") or []

        server = mcp_servers_with_tools.setdefault(instance_id, {
            "name": name,
            "displayName": display_name,
            "typeId": type_id,
            "allTools": False,
            "tools": [],
        })
        server["allTools"] = server["allTools"] or mcp_data.get("allTools") is True

        seen_tools = {tool["name"] for tool in server["tools"]}
        for tool in tools_list if isinstance(tools_list, list) else []:
            if not isinstance(tool, dict):
                continue
            tool_name = str(tool.get("name") or "").strip()
            if not tool_name or tool_name in seen_tools:
                continue
            if len(server["tools"]) >= MAX_TOOLS_PER_MCP_SERVER:
                if server["allTools"]:
                    # The agent gets every tool anyway; the saved list is only what's on show.
                    break
                raise InvalidRequestError(
                    f"An agent can use at most {MAX_TOOLS_PER_MCP_SERVER} tools of one MCP server; "
                    "attach all of its tools instead."
                )
            full_name = str(tool.get("fullName") or build_namespaced_tool_name(namespace_key(type_id, name), tool_name))
            if (
                len(tool_name) > _MAX_MCP_TOOL_NAME_CHARS or len(full_name) > _MAX_MCP_TOOL_FULL_NAME_CHARS
                or _has_control_chars(tool_name) or _has_control_chars(full_name)
            ):
                raise InvalidRequestError(f"MCP tool name {tool_name[:40]!r} is not a valid tool name.")
            seen_tools.add(tool_name)
            server["tools"].append({
                "name": tool_name,
                # Informational since the loader matches by raw name; when the client didn't
                # send one, store what discovery would call it rather than an invented name.
                "fullName": full_name,
                "description": str(tool.get("description") or "")[:_MAX_MCP_TOOL_DESCRIPTION_CHARS],
            })

        if len(mcp_servers_with_tools) > MAX_MCP_SERVERS_PER_AGENT:
            raise InvalidRequestError(f"An agent can have at most {MAX_MCP_SERVERS_PER_AGENT} MCP servers.")

    empty = [s["displayName"] for s in mcp_servers_with_tools.values() if not s["allTools"] and not s["tools"]]
    if empty:
        raise InvalidRequestError(
            f"Choose at least one tool for MCP server(s) {', '.join(empty)}, or attach all of their tools."
        )
    return mcp_servers_with_tools


def _mcp_servers_for_chat(
    attached: list[dict[str, Any]], enabled_tools: set[str] | None,
) -> list[dict[str, Any]]:
    """The attachments to load, narrowed to the chat's tool selection when it has one.

    `tools: None` makes the loader discover everything a server offers — an `allTools`
    attachment without a selection, and the assistant's servers, which have no list. A
    selection matches the saved tool names and, for those two, the `mcp_{namespace}_`
    prefix as well, so a tool the server added after the save still counts.
    """
    from app.agents.mcp.naming import instance_tag, namespace_key
    from app.agents.mcp.service import server_namespace

    if enabled_tools is None:
        return [{**server, "tools": None} if server.get("allTools") else server for server in attached]

    # A tagged name (`mcp_github_ab12_x`) also starts with the plain prefix (`mcp_github_`), so
    # each selected name belongs to the server with the longest prefix it matches. A graph
    # attachment carries no namespace, and the listing a selection came from tags it whenever an
    # older instance of its type is visible, so its tagged prefix counts too.
    by_prefix: dict[str, str] = {}
    for server in attached:
        if server.get("tools") is not None and not server.get("allTools"):
            continue
        by_prefix[f"mcp_{server_namespace(server)}_"] = server["instanceId"]
        if not server.get("namespace"):
            key = namespace_key(server.get("typeId"), server.get("name"))
            by_prefix[f"mcp_{key}_{instance_tag(server['instanceId'])}_"] = server["instanceId"]
    prefixed: dict[str, list[dict[str, Any]]] = {}
    for full_name in enabled_tools:
        matches = [prefix for prefix in by_prefix if isinstance(full_name, str) and full_name.startswith(prefix)]
        if not matches:
            continue
        prefix = max(matches, key=len)
        if tool_name := full_name[len(prefix):]:
            prefixed.setdefault(by_prefix[prefix], []).append({"name": tool_name, "fullName": full_name})

    selected: list[dict[str, Any]] = []
    for server in attached:
        tools = [tool for tool in server.get("tools") or [] if tool.get("fullName") in enabled_tools]
        known = {tool.get("fullName") for tool in tools}
        tools += [tool for tool in prefixed.get(server["instanceId"], []) if tool["fullName"] not in known]
        if tools:
            selected.append({**server, "tools": tools})
    return selected


async def _assert_mcp_servers_exist(
    mcp_servers_with_tools: dict[str, dict[str, Any]],
    config_service: ConfigurationService,
    org_id: str,
    user_id: str,
) -> dict[str, dict[str, Any]]:
    """An agent may only attach instances the caller can see — the org's, or their own
    personal ones; anything else would save fine and then fail every chat as "not found".
    Returns the resolved instances by id."""
    from app.edition_config import get_mcp_instance_resolved

    instance_ids = list(mcp_servers_with_tools)
    instances = await asyncio.gather(
        *[get_mcp_instance_resolved(instance_id, config_service, org_id, user_id) for instance_id in instance_ids]
    )
    missing = [
        mcp_servers_with_tools[instance_id].get("displayName") or instance_id
        for instance_id, instance in zip(instance_ids, instances)
        if not instance
    ]
    if missing:
        raise InvalidRequestError(f"MCP server(s) not found: {', '.join(missing)}.")
    return {instance_id: instance for instance_id, instance in zip(instance_ids, instances) if instance}


async def _resolve_mcp_attachments(
    mcp_servers_with_tools: dict[str, dict[str, Any]],
    agent: dict[str, Any],
    config_service: ConfigurationService,
    org_id: str,
    user_id: str,
    *,
    read_personal: bool,
    logger: Logger,
) -> dict[str, dict[str, Any]]:
    """The stored servers behind an edit's attachments. Every one must be a server the editor can
    see, unless the edition keeps the servers already on the agent (`keeps_attached_mcp_servers_on_edit`):
    then one stays whoever saves, since a co-editor may not see every server the agent uses and
    each person who runs the agent is checked then. `read_personal`: the agent is or becomes
    shared, so the kept servers are read as the org sees them, for the rule that no personal
    server goes on such an agent."""
    from app.edition_config import keeps_attached_mcp_servers_on_edit

    on_agent = (agent.get("mcpServers") or []) if keeps_attached_mcp_servers_on_edit() else []
    existing = {s["instanceId"]: s for s in on_agent if s.get("instanceId")}
    added = {i: a for i, a in mcp_servers_with_tools.items() if i not in existing}
    kept = set(mcp_servers_with_tools) - set(added)
    resolved = await _assert_mcp_servers_exist(added, config_service, org_id, user_id) if added else {}
    personal: dict[str, dict[str, Any]] = {}
    if kept and read_personal:
        try:
            personal = await _attached_personal_instances(kept, config_service, org_id)
        except Exception as e:
            logger.error(f"Could not check the MCP servers of agent {agent.get('_key')} before saving it: {error_text(e)}")
            raise _mcp_attachments_unreadable() from e
    for instance_id in kept:
        stored = existing[instance_id]
        resolved[instance_id] = personal.get(instance_id) or {
            "name": stored.get("name") or stored.get("displayName"), "typeId": stored.get("typeId"),
        }
    return resolved


def _bind_mcp_attachments_to_instances(
    mcp_servers_with_tools: dict[str, dict[str, Any]], instances: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """The attachments with their name and type taken from the stored servers, not the request:
    otherwise a request could label a server anything, or leave out its type to slip past the
    one-server-per-type rule."""
    bound: dict[str, dict[str, Any]] = {}
    seen_type_ids: dict[str, str] = {}
    for instance_id, attachment in mcp_servers_with_tools.items():
        instance = instances.get(instance_id) or {}
        type_id = instance.get("typeId") or None
        if type_id:
            other = seen_type_ids.setdefault(type_id, instance_id)
            if other != instance_id:
                raise InvalidRequestError(
                    f"Cannot attach two MCP server instances of the same type ('{type_id}') to one agent."
                )
        bound[instance_id] = {**attachment, "name": instance.get("name") or attachment["name"], "typeId": type_id}
    return bound


async def _attached_personal_instances(
    instance_ids: set[str], config_service: ConfigurationService, org_id: str,
) -> dict[str, dict[str, Any]]:
    """The personal servers among `instance_ids`, whoever owns them. Looked up as the org sees
    them, not as the editor does: a co-editor can't resolve the owner's personal server, and a
    lookup that drops what it can't see would let sharing slip past the rule."""
    from app.agents.mcp.service import find_personal_instance_for_admin

    found = await asyncio.gather(*[
        find_personal_instance_for_admin(instance_id, config_service, org_id, raise_on_error=True)
        for instance_id in instance_ids
    ])
    return {instance["_id"]: instance for instance in found if instance}


def _mcp_attachments_unreadable() -> AgentError:
    return AgentError(
        "This agent's MCP servers couldn't be checked, so it can't be shared right now. Please try again in a moment.",
        status_code=503,
    )


def _or_runs_as_a_service_account() -> str:
    """How a refusal names the agents other people run: one shared with the organization, and a
    service agent where service agents keep their own access (`AgentCallerPolicy`)."""
    from app.modules.agents.caller_policy import get_agent_caller_policy

    return " or runs as a service account" if get_agent_caller_policy().service_agents_keep_their_own_access() else ""


def _assert_no_personal_mcp_servers(
    instances: dict[str, dict[str, Any]], *, shared_with_org: bool, service_account: bool,
) -> None:
    """A personal MCP server holds one user's credentials and is visible to that user only;
    an agent other people run could never load it."""
    if not (shared_with_org or service_account):
        return
    from app.agents.mcp.service import is_personal

    personal = [instance.get("name") or instance_id for instance_id, instance in instances.items() if is_personal(instance)]
    if personal:
        raise InvalidRequestError(
            f"Personal MCP servers ({', '.join(personal)}) can't be attached to an agent that is shared "
            f"with the organization{_or_runs_as_a_service_account()}."
        )


async def _read_agent_mcp_attachments(
    agent_full_id: str, graph_provider: IGraphDBProvider, transaction: str,
) -> tuple[list[str], list[str], list[str], list[str]]:
    """The agent's MCP server nodes and their tool nodes, as (server keys, server ids, tool keys,
    tool ids)."""
    server_keys: list[str] = []
    server_ids: list[str] = []
    for edge in await graph_provider.get_edges_from_node(
        agent_full_id, CollectionNames.AGENT_HAS_MCP_SERVER.value, transaction=transaction,
    ):
        server_id = edge.get("_to")
        if server_id:
            server_ids.append(server_id)
            parts = server_id.split("/", 1)
            if len(parts) == SPLIT_PATH_EXPECTED_PARTS:
                server_keys.append(parts[1])

    tool_keys: list[str] = []
    tool_ids: list[str] = []
    for server_id in server_ids:
        for edge in await graph_provider.get_edges_from_node(
            server_id, CollectionNames.MCP_SERVER_HAS_TOOL.value, transaction=transaction,
        ):
            tool_id = edge.get("_to")
            if tool_id:
                tool_ids.append(tool_id)
                parts = tool_id.split("/", 1)
                if len(parts) == SPLIT_PATH_EXPECTED_PARTS:
                    tool_keys.append(parts[1])
    return server_keys, server_ids, tool_keys, tool_ids


async def _remove_mcp_servers(
    server_keys: list[str], tool_keys: list[str], graph_provider: IGraphDBProvider, logger: Logger,
) -> None:
    """Best-effort removal of MCP server nodes, their tool nodes and every link to them;
    failures are only logged."""
    for key in server_keys:
        server_id = f"{CollectionNames.AGENT_MCP_SERVERS.value}/{key}"
        for edge_collection in (CollectionNames.AGENT_HAS_MCP_SERVER.value, CollectionNames.MCP_SERVER_HAS_TOOL.value):
            try:
                await graph_provider.delete_all_edges_for_node(server_id, edge_collection)
            except Exception as cleanup_error:
                _cleanup_failed(logger, cleanup_error, collection=edge_collection)
    for keys, collection in (
        (tool_keys, CollectionNames.AGENT_TOOLS.value), (server_keys, CollectionNames.AGENT_MCP_SERVERS.value),
    ):
        if not keys:
            continue
        try:
            await graph_provider.delete_nodes(keys, collection)
        except Exception as cleanup_error:
            _cleanup_failed(logger, cleanup_error, collection=collection, nodes=len(keys))


async def _create_mcp_server_edges(
    agent_key: str,
    mcp_servers_with_tools: dict[str, dict[str, Any]],
    user_info: dict[str, Any],
    user_key: str,
    graph_provider: IGraphDBProvider,
    logger: Logger,
    transaction: str | None = None,
    *,
    raise_on_failure: bool = False,
    written_server_keys: list[str] | None = None,
    written_tool_keys: list[str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Create MCP server nodes and edges for an agent using batch operations.

    Mirrors `_create_toolset_edges`, keyed by `instanceId` instead of name.
    MCP server nodes never carry credentials — auth is resolved at chat time
    from `/services/mcp/credentials/{instanceId}/{ownerId}` (etcd), same as
    the attach-time Node/Python validation that already rejects secrets here.
    A node write the store refuses (answers False) is returned as a failure unless
    `raise_on_failure`; one that raises always propagates. A caller running this in its
    own transaction needs `raise_on_failure`: on Neo4j a failed
    statement has already doomed that transaction, and a deadlock must reach
    the retry helper as itself.

    The agent is linked to the servers last, once each has its tools, so nothing reading the
    agent sees a server half built. `written_server_keys` and `written_tool_keys`, when given,
    receive each node key before any write starts, so a caller can remove whatever this left
    behind if it fails midway: on Neo4j without explicit transactions a rollback undoes
    nothing.
    """
    created_mcp_servers: list[dict[str, Any]] = []
    failed_mcp_servers: list[dict[str, Any]] = []
    time = get_epoch_timestamp_in_ms()

    if not mcp_servers_with_tools:
        return created_mcp_servers, failed_mcp_servers

    # Prepare all MCP server nodes
    mcp_server_nodes = []
    mcp_server_mapping = {}  # Map instance_id to node key/tools

    for instance_id, mcp_data in mcp_servers_with_tools.items():
        mcp_server_key = str(uuid.uuid4())
        if written_server_keys is not None:
            written_server_keys.append(mcp_server_key)
        name = mcp_data["name"]
        display_name = mcp_data["displayName"]
        type_id = mcp_data.get("typeId")
        tools_list = mcp_data["tools"]

        mcp_server_node = {
            "_key": mcp_server_key,
            "instanceId": instance_id,
            "name": name,
            "displayName": display_name,
            "allTools": bool(mcp_data.get("allTools")),
            "userId": user_info["userId"],
            "createdBy": user_key,
            "createdAtTimestamp": time,
            "updatedAtTimestamp": time
        }
        if type_id:
            mcp_server_node["typeId"] = type_id

        mcp_server_nodes.append(mcp_server_node)
        mcp_server_mapping[instance_id] = {
            "key": mcp_server_key,
            "name": name,
            "displayName": display_name,
            "tools": tools_list
        }

    # Batch create all MCP server nodes
    result = await graph_provider.batch_upsert_nodes(
        _in_org(mcp_server_nodes), CollectionNames.AGENT_MCP_SERVERS.value, transaction=transaction
    )
    if not result:
        if raise_on_failure:
            ensure_written(result, "the agent's MCP servers")
        return created_mcp_servers, [{"name": "all", "error": "Failed to create MCP server nodes"}]

    # Prepare all tool nodes and edges (tools live in the shared AGENT_TOOLS
    # collection, same as toolset tools)
    tool_nodes = []
    mcp_server_tool_edges = []
    tool_mapping = {}  # Map full_name to tool_key

    for mcp_info in mcp_server_mapping.values():
        for tool_data in mcp_info["tools"]:
            tool_name = tool_data["name"]
            full_name = tool_data["fullName"]
            description = tool_data["description"]

            tool_key = str(uuid.uuid4())
            if written_tool_keys is not None:
                written_tool_keys.append(tool_key)

            tool_node = {
                "_key": tool_key,
                "name": tool_name,
                "fullName": full_name,
                "toolsetName": mcp_info["name"],
                "description": description,
                "createdBy": user_key,
                "createdAtTimestamp": time,
                "updatedAtTimestamp": time
            }

            tool_nodes.append(tool_node)
            tool_mapping[full_name] = {
                "key": tool_key,
                "name": tool_name,
                "mcpServer": mcp_info["name"]
            }

            # Prepare mcpServer -> tool edge
            mcp_server_tool_edges.append({
                "_from": f"{CollectionNames.AGENT_MCP_SERVERS.value}/{mcp_info['key']}",
                "_to": f"{CollectionNames.AGENT_TOOLS.value}/{tool_key}",
                "createdAtTimestamp": time,
                "updatedAtTimestamp": time,
            })

    # Batch create all tool nodes. Must raise on failure: edge creation below points at
    # these node keys, and some graph providers create edges via MATCH/MERGE that succeeds
    # silently even when the referenced node was never created.
    if tool_nodes:
        result = await graph_provider.batch_upsert_nodes(
            _in_org(tool_nodes), CollectionNames.AGENT_TOOLS.value, transaction=transaction
        )
        if not result:
            raise RuntimeError("Failed to create MCP tool nodes")

    # Batch create mcpServer -> tool edges. Re-raise: a swallowed failure here leaves tools
    # listed in the response with no MCP_SERVER_HAS_TOOL edge actually connecting them.
    if mcp_server_tool_edges:
        ensure_written(await graph_provider.batch_create_edges(
            mcp_server_tool_edges, CollectionNames.MCP_SERVER_HAS_TOOL.value, transaction=transaction
        ), "the MCP servers' tool links")

    agent_mcp_server_edges = [
        {
            "_from": f"{CollectionNames.AGENT_INSTANCES.value}/{agent_key}",
            "_to": f"{CollectionNames.AGENT_MCP_SERVERS.value}/{mcp_info['key']}",
            "createdAtTimestamp": time,
            "updatedAtTimestamp": time,
        }
        for mcp_info in mcp_server_mapping.values()
    ]

    # Batch create agent -> mcpServer edges, last. Re-raise: every caller turns it into a
    # failed save, and swallowing it would report "success" with servers never linked.
    ensure_written(await graph_provider.batch_create_edges(
        agent_mcp_server_edges, CollectionNames.AGENT_HAS_MCP_SERVER.value, transaction=transaction
    ), "the agent's MCP server links")

    # Build response with created MCP servers and tools
    for mcp_info in mcp_server_mapping.values():
        created_tools = []
        for tool_data in mcp_info["tools"]:
            full_name = tool_data["fullName"]
            if full_name in tool_mapping:
                created_tools.append({
                    "name": tool_mapping[full_name]["name"],
                    "fullName": full_name,
                    "key": tool_mapping[full_name]["key"]
                })

        created_mcp_servers.append({
            "name": mcp_info["name"],
            "displayName": mcp_info["displayName"],
            "key": mcp_info["key"],
            "tools": created_tools
        })

    return created_mcp_servers, failed_mcp_servers


async def _unlink_failed_mcp_servers(
    agent_full_id: str,
    accounted: set[str],
    graph_provider: IGraphDBProvider,
    logger: Logger,
) -> bool:
    """After an MCP server failed to attach, remove whatever of it stayed linked to
    the agent: a rollback undoes nothing on Neo4j with NEO4J_CREATE_TRANSACTIONS=false,
    so the agent->server link may have landed before a later write failed. Links
    not in *accounted* (servers attached, or already handled) are that leftover.
    Returns whether the agent is known to be free of it."""
    agent_link = CollectionNames.AGENT_HAS_MCP_SERVER.value
    tool_link = CollectionNames.MCP_SERVER_HAS_TOOL.value
    try:
        edges = await graph_provider.get_edges_from_node_with_target_name(agent_full_id, agent_link, raise_on_error=True)
    except Exception as read_error:
        _cleanup_failed(logger, read_error, collection=agent_link)
        return False
    leftover = [e["_to"] for e in edges or [] if e.get("_to") and e["_to"] not in accounted]
    accounted.update(leftover)
    for server_id in leftover:
        try:
            await graph_provider.delete_all_edges_for_node(server_id, agent_link)
        except Exception as cleanup_error:
            _cleanup_failed(logger, cleanup_error, collection=agent_link)
            return False
        # Unlinked, the server and its tools are never read again, so this is tidy-up only.
        try:
            tool_keys = [
                e["_to"].split("/", 1)[1]
                for e in await graph_provider.get_edges_from_node(server_id, tool_link) or []
                if "/" in (e.get("_to") or "")
            ]
            await graph_provider.delete_all_edges_for_node(server_id, tool_link)
            if tool_keys:
                await graph_provider.delete_nodes(tool_keys, CollectionNames.AGENT_TOOLS.value)
            await graph_provider.delete_nodes([server_id.split("/", 1)[1]], CollectionNames.AGENT_MCP_SERVERS.value)
        except Exception as cleanup_error:
            _cleanup_failed(logger, cleanup_error, collection=CollectionNames.AGENT_MCP_SERVERS.value)
    return True


async def _attach_mcp_servers_to_new_agent(
    agent_key: str,
    mcp_servers_with_tools: dict[str, dict[str, Any]],
    user_info: dict[str, Any],
    user_key: str,
    graph_provider: IGraphDBProvider,
    logger: Logger,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Attach each MCP server to an agent whose create has committed, one
    transaction per server, so one that fails is reported and leaves the agent
    and the other servers in place (the create's "partial_success")."""
    store = GraphDataStore(logger, graph_provider)
    agent_full_id = f"{CollectionNames.AGENT_INSTANCES.value}/{agent_key}"
    created: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    accounted: set[str] = set()

    async def attach(
        tx_store: "TransactionStore", one: dict[str, dict[str, Any]], server_keys: list[str], tool_keys: list[str],
    ) -> list[dict[str, Any]]:
        attached, _ = await _create_mcp_server_edges(
            agent_key, one, user_info, user_key, graph_provider, logger,
            transaction=tx_store.txn, raise_on_failure=True,
            written_server_keys=server_keys, written_tool_keys=tool_keys,
        )
        return attached

    for instance_id, mcp_data in mcp_servers_with_tools.items():
        server_keys: list[str] = []
        tool_keys: list[str] = []
        try:
            attached = await store.execute_in_transaction(
                attach, {instance_id: mcp_data}, server_keys, tool_keys, explicit=True,
            )
        except Exception as e:
            error_class.log_failure(
                logger, "agent.route.failed", e, op="attach_mcp_server", include_error_text=False, mcp_server_id=instance_id,
            )
            name = mcp_data["displayName"]
            if await _unlink_failed_mcp_servers(agent_full_id, accounted, graph_provider, logger):
                # The agent is linked last, so a failed try leaves nodes linked to nothing; without
                # a real transaction they outlive the rollback.
                await _remove_mcp_servers(server_keys, tool_keys, graph_provider, logger)
                error = (
                    f"We couldn't add {name} to the agent. "
                    "Edit the agent to add it again; if it keeps failing, contact your admin."
                )
            else:
                error = (
                    f"We couldn't fully add {name} to the agent, so it may be partly attached. "
                    f"Edit the agent to remove {name} and add it again; if it keeps failing, contact your admin."
                )
            failed.append({"name": mcp_data["name"], "error": error})
            continue
        created.extend(attached)
        accounted.update(f"{CollectionNames.AGENT_MCP_SERVERS.value}/{server['key']}" for server in attached)
    return created, failed


async def _create_knowledge_edges(
    agent_key: str,
    knowledge_sources: dict[str, dict[str, Any]],
    user_key: str,
    graph_provider: IGraphDBProvider,
    logger: Logger,
    transaction: str | None = None,
    written_keys: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Create knowledge nodes and edges for agent using batch operations.

    ``written_keys``, when given, receives each knowledge node key before any write
    starts, so a caller can remove whatever this left behind if it fails midway.
    """
    created_knowledge = []
    time = get_epoch_timestamp_in_ms()

    if not knowledge_sources:
        return created_knowledge

    # Prepare all knowledge nodes
    knowledge_nodes = []
    knowledge_mapping = {}

    for connector_id, knowledge_data in knowledge_sources.items():
        knowledge_key = str(uuid.uuid4())
        if written_keys is not None:
            written_keys.append(knowledge_key)
        filters = knowledge_data["filters"]

        # Schema expects filters as a stringified JSON, not a dict
        filters_str = json.dumps(filters) if isinstance(filters, dict) else str(filters)

        knowledge_node = {
            "_key": knowledge_key,
            "connectorId": connector_id,
            "filters": filters_str,
            "createdBy": user_key,
            "createdAtTimestamp": time,
            "updatedAtTimestamp": time
        }

        knowledge_nodes.append(knowledge_node)
        knowledge_mapping[connector_id] = {
            "key": knowledge_key,
            "filters": filters
        }

    # Raise, as the toolset and MCP helpers do: returning quietly reported success
    # for an agent whose previous knowledge update_agent had just removed.
    result = await graph_provider.batch_upsert_nodes(
        _in_org(knowledge_nodes), CollectionNames.AGENT_KNOWLEDGE.value, transaction=transaction
    )
    if not result:
        raise RuntimeError("Failed to create knowledge nodes")

    # Prepare agent -> knowledge edges
    agent_knowledge_edges = [
        {
            "_from": f"{CollectionNames.AGENT_INSTANCES.value}/{agent_key}",
            "_to": f"{CollectionNames.AGENT_KNOWLEDGE.value}/{knowledge_info['key']}",
            "createdAtTimestamp": time,
            "updatedAtTimestamp": time,
        }
        for knowledge_info in knowledge_mapping.values()
    ]

    # Batch create agent -> knowledge edges
    result = await graph_provider.batch_create_edges(
        agent_knowledge_edges, CollectionNames.AGENT_HAS_KNOWLEDGE.value, transaction=transaction
    )
    if not result:
        raise RuntimeError("Failed to link knowledge to the agent")

    # Build response
    created_knowledge.extend(
        {
            "connectorId": connector_id,
            "key": knowledge_info["key"],
            "filters": knowledge_info["filters"],
        }
        for knowledge_info in knowledge_mapping.values()
    )

    return created_knowledge


async def _remove_knowledge_nodes(keys: list[str], graph_provider: IGraphDBProvider, logger: Logger) -> None:
    """Best-effort removal of knowledge nodes and their agent links; failures are only logged."""
    for key in keys:
        try:
            await graph_provider.delete_all_edges_for_node(
                f"{CollectionNames.AGENT_KNOWLEDGE.value}/{key}", CollectionNames.AGENT_HAS_KNOWLEDGE.value,
            )
        except Exception as cleanup_error:
            _cleanup_failed(logger, cleanup_error, collection=CollectionNames.AGENT_HAS_KNOWLEDGE.value)
    try:
        await graph_provider.delete_nodes(keys, CollectionNames.AGENT_KNOWLEDGE.value)
    except Exception as cleanup_error:
        _cleanup_failed(logger, cleanup_error, collection=CollectionNames.AGENT_KNOWLEDGE.value, nodes=len(keys))


async def _finish_unlinking_old(
    agent_full_id: str,
    edge_collection: str,
    old_ids: list[str],
    deleted_old_ids: list[str],
    new_ids: set[str],
    graph_provider: IGraphDBProvider,
    logger: Logger,
) -> bool:
    """After a save failed partway through unlinking the agent's old attachments, finish
    unlinking them where the writes persisted (a rollback that undoes nothing). Returns
    whether it did, so the caller can remove the old nodes too.

    Acts only on evidence read back from the graph: a new link still present, or a
    removed old link still gone. A real rollback restores the old links and drops the
    new ones, and a failed read shows nothing, so both are left as they are. Best effort
    throughout; failures are logged.
    """
    try:
        edges = await graph_provider.get_edges_from_node(agent_full_id, edge_collection)
    except Exception as read_error:
        _cleanup_failed(logger, read_error, collection=edge_collection)
        return False
    linked = {edge.get("_to") for edge in edges or []}
    remaining_old = [old_id for old_id in old_ids if old_id in linked]
    if new_ids:
        persisted = bool(linked & new_ids)
    else:
        persisted = any(old_id not in linked for old_id in deleted_old_ids)
    if not persisted:
        return False
    for old_id in remaining_old:
        try:
            await graph_provider.delete_all_edges_for_node(old_id, edge_collection)
        except Exception as cleanup_error:
            _cleanup_failed(logger, cleanup_error, collection=edge_collection)
    return True


async def _remove_toolsets(
    toolset_keys: list[str], tool_keys: list[str], graph_provider: IGraphDBProvider, logger: Logger,
) -> None:
    """Best-effort removal of toolset nodes, their tool nodes and every link to them;
    failures are only logged."""
    for key in toolset_keys:
        toolset_id = f"{CollectionNames.AGENT_TOOLSETS.value}/{key}"
        for edge_collection in (CollectionNames.AGENT_HAS_TOOLSET.value, CollectionNames.TOOLSET_HAS_TOOL.value):
            try:
                await graph_provider.delete_all_edges_for_node(toolset_id, edge_collection)
            except Exception as cleanup_error:
                _cleanup_failed(logger, cleanup_error, collection=edge_collection)
    for keys, collection in ((tool_keys, CollectionNames.AGENT_TOOLS.value), (toolset_keys, CollectionNames.AGENT_TOOLSETS.value)):
        if not keys:
            continue
        try:
            await graph_provider.delete_nodes(keys, collection)
        except Exception as cleanup_error:
            _cleanup_failed(logger, cleanup_error, collection=collection, nodes=len(keys))


async def _finish_removing_old_knowledge(
    agent_full_id: str,
    old_ids: list[str],
    old_keys: list[str],
    deleted_old_ids: list[str],
    new_keys: list[str],
    graph_provider: IGraphDBProvider,
    logger: Logger,
) -> None:
    """After a knowledge save failed partway through removing the old links, finish
    removing them where the writes persisted (see `_finish_unlinking_old`)."""
    new_ids = {f"{CollectionNames.AGENT_KNOWLEDGE.value}/{key}" for key in new_keys}
    if not await _finish_unlinking_old(
        agent_full_id, CollectionNames.AGENT_HAS_KNOWLEDGE.value, old_ids, deleted_old_ids, new_ids,
        graph_provider, logger,
    ):
        return
    # Old knowledge nodes with no link are never read, so removing them is tidy-up only.
    if old_keys:
        try:
            await graph_provider.delete_nodes(old_keys, CollectionNames.AGENT_KNOWLEDGE.value)
        except Exception as cleanup_error:
            _cleanup_failed(logger, cleanup_error, collection=CollectionNames.AGENT_KNOWLEDGE.value, nodes=len(old_keys))


def _parse_skills(raw_skills: list[Any]) -> list[str]:
    """Parse the agent payload's `skills: [{name}] | [name, ...]` field into
    a de-duplicated, order-preserving list of skill names.

    Unlike `_parse_toolsets`/`_parse_knowledge_sources`, this never creates
    anything: skill NODES already exist in `agentSkills` (owned by the
    Skills management API — `api/routes/skills.py`), so agent create/update
    only ever links to a skill that's already there. `_create_skill_edges`
    below re-validates existence/ownership at write time regardless of
    what the client claims here.
    """
    names: list[str] = []
    seen: set[str] = set()
    if not raw_skills or not isinstance(raw_skills, list):
        return names
    for entry in raw_skills:
        name = entry.get("name") if isinstance(entry, dict) else entry if isinstance(entry, str) else None
        if not isinstance(name, str):
            continue
        name = name.strip()
        if name and name not in seen:
            seen.add(name)
            names.append(name)
    return names


async def _skill_creations(
    names: list[str], user_key: str, graph_provider: IGraphDBProvider, transaction: str | None = None,
) -> dict[str, Mapping[str, Any] | None]:
    """The creation of the skill under each name now (`GraphSkillStore.creation`)."""
    from app.core.org_context import current_org_id
    from app.edition_services import skill_store

    store = skill_store(graph_provider, current_org_id(), user_key)
    return {name: await store.creation(name, transaction=transaction) for name in names}


def _links_creation(
    link: Mapping[str, Any], creation: Mapping[str, Any], earlier: Mapping[str, Any] | None,
) -> bool:
    """Whether an agent's skill link was made to the creation of the skill that holds its name now. A link made before
    links carried the generation counts when `earlier`, the creation read before the read that found the link, is this
    same one: a skill's delete takes its links with it, so a link found while one creation held the name throughout
    was made to it. A skill from before generations gets its first on an edit, which keeps its creation's time and
    author; a skill created again under the name has its own."""
    if link.get("toGeneration"):
        return link["toGeneration"] == creation.get("generation")
    if earlier is None:
        return False
    if earlier.get("generation") is None and creation.get("generation") is not None:
        return all(earlier.get(f) == creation.get(f) for f in ("createdAtTimestamp", "createdBy"))
    return earlier.get("generation") == creation.get("generation")


async def _create_skill_edges(
    agent_key: str,
    skill_names: list[str],
    user_key: str,
    graph_provider: IGraphDBProvider,
    logger: Logger,
    transaction: str | None = None,
    already_linked: Mapping[str | None, Mapping[str, Any]] | None = None,
    earlier_creations: Mapping[str, Mapping[str, Any] | None] | None = None,
) -> list[str]:
    """Create `agentHasSkill` edges from an agent to each assigned skill —
    mirrors `_create_toolset_edges`/`_create_knowledge_edges` in shape, but
    never creates a skill node: skills are owned by the Skills management
    API, this only links to ones that already exist.

    A name is only linked when the skill store, scoped to the acting user in
    the bound org, reads it as theirs or a builtin: assignment is how a custom skill is shared, so only its owner
    can share it. Any name that doesn't resolve is logged
    and skipped rather than failing the whole create/update — a stale
    skill reference in the payload should never block agent creation.

    A name in `already_linked` (the agent's links before this save, by name) is linked again without those checks
    while it names the same creation of the skill: a save keeps what the agent has, so a skill switched off,
    deprecated or owned by someone else stays assigned, and the run decides whether to use it (`skills.offer`). A
    skill created under that name since is another skill, and is checked like any new name. A link without a
    generation needs its name's creation in `earlier_creations`, read before the link was (`_links_creation`).
    """
    if not skill_names:
        return []
    already_linked = already_linked or {}
    earlier_creations = earlier_creations or {}

    from app.agent_loop_lib.modules.providers.skills.base import SkillStatus
    from app.agents.agent_loop.skills.graph_store import SkillVisibility, member_teams
    from app.core.org_context import current_org_id
    from app.edition_services import skill_store

    org_id = current_org_id()
    # A skill shared with the user (by name, a team of theirs or the org) can be linked as their own can.
    store = skill_store(graph_provider, org_id, user_key, visibility=SkillVisibility.of(
        [user_key], teams=await member_teams(graph_provider, org_id, [user_key]),
    ))
    skills_collection = CollectionNames.AGENT_SKILLS.value
    time = get_epoch_timestamp_in_ms()
    edges: list[dict[str, Any]] = []
    linked_names: list[str] = []

    for name in skill_names:
        creation = await store.creation(name, transaction=transaction)
        prior = already_linked.get(name)
        status, kept_at = None, None
        if prior is not None and creation is not None and _links_creation(prior, creation, earlier_creations.get(name)):
            status, kept_at = SkillStatus.ACTIVE.value, int(prior.get("createdAtTimestamp") or 0)
        if status is None:
            status = await store.get_status(name, transaction=transaction)
        if status is None:
            log_event(logger, "agent.skill.skipped", reason=await store.hidden_reason(name, transaction=transaction), skill=name)
            continue
        if status != SkillStatus.ACTIVE.value:
            # Mirrors the picker (`GET /skills?status=active`, see
            # `SkillsApi.listAssignableSkills`) — closes the gap where a
            # direct API call could still newly assign a disabled or
            # deprecated skill the UI never offers.
            log_event(logger, "agent.skill.skipped", reason="inactive", skill=name)
            continue
        edge: dict[str, Any] = {
            "_from": f"{CollectionNames.AGENT_INSTANCES.value}/{agent_key}",
            "_to": f"{skills_collection}/{org_id}_{name}",
            "skillName": name,
            # A link kept keeps when it was first made, not this worker's clock.
            "createdAtTimestamp": kept_at if kept_at is not None else time,
            "updatedAtTimestamp": time,
        }
        if creation is not None and creation.get("generation"):
            edge["toGeneration"] = creation["generation"]
        edges.append(edge)
        linked_names.append(name)

    if edges:
        ensure_written(
            await graph_provider.batch_create_edges(edges, CollectionNames.AGENT_HAS_SKILL.value, transaction=transaction),
            "the agent's skill links",
        )
    return linked_names


# One check for a removed or switched-off account, beside the other user lookups (OSS #6676).
_is_live_identity = is_live_identity


async def _resolve_service_account_binding(
    service_account_user_id: str,
    graph_provider: IGraphDBProvider,
    caller_org_id: str,
) -> str:
    """The `userId` of a service account an agent is being bound to.

    Takes the account's `userId` — what the service-accounts API hands the
    screen — and gives the same `userId` back, so what is stored is what a
    picker sends and what it reads afterwards. The graph node's own key is
    deliberately not used: it is minted locally and means nothing to the
    service-accounts API, so a screen could neither send it nor match an
    existing binding against the list it shows.

    Refuses anything that is not a live service account of the caller's own
    organisation. `kind` is the only thing trusted for "is this a service
    account". It is told to the graph by user management rather than worked
    out here, and without it this would have to fall back to the reserved
    address, which would let an administrator aim an agent at a colleague
    instead — the whole point of binding is to stop one person's reach being
    lent out.

    A deleted account is refused too. Soft-delete leaves the node in place and
    only clears `isActive` (`entity.py` `_handle_user_deleted`), so `kind`
    alone would still accept it and an agent would keep searching with the
    reach of an account an administrator has removed.

    The same 400 covers missing, wrong-org, not-a-service-account and deleted,
    so this cannot be used to find out which user ids exist in another
    organisation.
    """
    wanted = str(service_account_user_id or "").strip()
    if not wanted:
        raise InvalidRequestError("Choose a service account for this agent to search as.")

    # raise_on_error, so a database that is down surfaces as a failure rather
    # than as "no such account" — an administrator told the wrong one of those
    # goes looking for a problem that is not there.
    from app.edition_config import user_lookup_scope

    account = await graph_provider.get_user_by_user_id(wanted, raise_on_error=True, **user_lookup_scope(caller_org_id))
    caller_org = str(caller_org_id or "").strip()
    account_org = str((account or {}).get("orgId") or "").strip()

    if (
        not account
        or not caller_org
        or account_org != caller_org
        or (account or {}).get("kind") != "service"
        or not _is_live_identity(account)
    ):
        raise InvalidRequestError(
            "That service account was not found in this organisation. Choose one "
            "from Workspace \u2192 Service accounts, or create one there first."
        )

    return wanted


async def _checked_service_account_binding(
    requested: object,
    graph_provider: IGraphDBProvider,
    caller_org_id: str,
    *,
    is_service_account: bool,
    admin_check: Callable[[], Awaitable[None]],
    current: object = None,
) -> str | None:
    """The binding to store, refusing one the agent could not use, and one
    whoever is asking is not entitled to set.

    `None` is allowed on any agent. It means "search as the creator", which is
    where every unbound agent already sits, and every agent document carries
    this field as null — so a client that reads an agent and sends it back
    unchanged must not be turned away.

    Anything else is only meaningful on a service agent, and is refused rather
    than quietly dropped: dropping it would leave an agent searching as its
    creator, the wider identity, while whoever asked believed they had narrowed
    it. On update, "is a service agent" means what the agent will be once the
    request is applied, so one request may convert an agent and bind it.
    """
    stored = str(current or "").strip() or None
    asked = None if requested is None else str(requested or "").strip()

    # Only an administrator picks the account, and that is what `admin_check`
    # refuses. A value that is not changing passes for anyone, because every
    # agent document carries this field and a client that reads an agent and
    # saves it back sends it every time — an owner editing a bound agent's
    # name would otherwise be turned away. Clearing counts as a change: it
    # returns the agent to searching as its creator, which is the wider
    # identity an administrator bound it to get away from.
    if asked != stored:
        await admin_check()

    if asked is None:
        return None
    if not is_service_account:
        raise InvalidRequestError(
            "Only a service agent searches as a service account. Make this "
            "a service agent first, or leave the binding alone."
        )
    return await _resolve_service_account_binding(
        asked, graph_provider, caller_org_id,
    )


async def _checked_api_toolset_tools(
    raw: object, config_service: ConfigurationService, org_id: str, *, service_account: bool,
) -> list[str]:
    """The API toolset operations to store on an agent, each one checked to exist in the org."""
    if raw == []:
        return []
    try:
        return await api_toolset_attachments.checked_attachments(
            ApiToolsetStore(config_service), org_id, raw, service_account=service_account,
        )
    except ApiToolsetError as e:
        raise InvalidRequestError(str(e)) from e


async def _assert_toolsets_visible(
    toolsets_with_tools: dict[str, dict[str, Any]],
    config_service: ConfigurationService,
    org_id: str,
    user_id: str,
) -> dict[str, dict[str, Any]]:
    """An agent may only attach toolset instances the editor can see — the org's, or their own
    personal ones; anything else would save fine and then fail every chat. Attachments without an
    instance (saved before instances existed) are left as they are. Returns the instances by id."""
    from app.agents.toolset_store import is_personal
    from app.edition_config import get_toolset_by_id

    attached = {ts["instanceId"]: ts for ts in toolsets_with_tools.values() if ts.get("instanceId")}
    found = await asyncio.gather(*[get_toolset_by_id(instance_id, config_service, org_id) for instance_id in attached])
    visible = {
        instance_id: instance
        for instance_id, instance in zip(attached, found)
        if instance and (not is_personal(instance) or instance.get("createdBy") == user_id)
    }
    missing = [ts.get("instanceName") or ts.get("displayName") or instance_id for instance_id, ts in attached.items() if instance_id not in visible]
    if missing:
        raise InvalidRequestError(f"Action(s) not found: {', '.join(missing)}.")
    return visible


def _names_an_instance(toolsets_with_tools: dict[str, dict[str, Any]]) -> bool:
    return any(ts.get("instanceId") for ts in toolsets_with_tools.values())


async def _attached_personal_toolsets(
    instance_ids: set[str], config_service: ConfigurationService, org_id: str,
) -> dict[str, dict[str, Any]]:
    """The personal toolset instances among `instance_ids`, whoever owns them (as for MCP servers,
    a co-editor can't resolve the owner's, and dropping what it can't see would let sharing past)."""
    from app.agents.toolset_store import find_personal_instance

    found = await asyncio.gather(*[
        find_personal_instance(config_service, org_id, instance_id, raise_on_error=True) for instance_id in instance_ids
    ])
    return {instance["_id"]: instance for instance in found if instance}


def _toolset_attachments_unreadable() -> AgentError:
    return AgentError(
        "This agent's actions couldn't be checked, so it can't be shared right now. Please try again in a moment.",
        status_code=503,
    )


def _assert_no_personal_toolsets(
    instances: dict[str, dict[str, Any]], *, shared_with_org: bool, service_account: bool,
) -> None:
    """A personal action holds one user's sign-in and is visible to that user only; an agent other
    people run could never use it."""
    if not (shared_with_org or service_account):
        return
    from app.agents.toolset_store import is_personal

    personal = [instance.get("instanceName") or instance_id for instance_id, instance in instances.items() if is_personal(instance)]
    if personal:
        raise InvalidRequestError(
            f"Personal actions ({', '.join(personal)}) can't be attached to an agent that is shared "
            f"with the organization{_or_runs_as_a_service_account()}."
        )


async def _assert_knowledge_sources_exist(
    connector_ids: Iterable[str], graph_provider: IGraphDBProvider, org_id: str, *, user_id: str, user_key: str,
) -> None:
    """Every knowledge source attached to an agent must exist and be visible in the caller's
    organisation. A connectorId that resolves to nothing would be stored and then resolve to an
    unknown source on every turn, so it is refused here, as a missing action or MCP server is.
    A collection or a personal connector the caller cannot open is refused in the same words: the
    agent would show them its name. Give only the sources a save adds, so that an editor can still
    save an agent somebody else gave such a source."""
    ids = list(dict.fromkeys(connector_ids))
    if not ids:
        return
    try:
        apps = await graph_provider.get_org_apps(org_id, active_only=False, raise_on_error=True, app_ids=ids)
        found = {str(a.get("_key") or a.get("id")) for a in apps}
        private = {
            str(a.get("_key") or a.get("id")) for a in apps
            if (a.get("type") == Connectors.KNOWLEDGE_BASE.value or a.get("scope") == ConnectorScope.PERSONAL.value)
            and a.get("createdBy") not in (user_id, user_key)
        }
        if private:
            opens = await graph_provider.get_user_apps(user_key)
            found -= private - {str(a.get("_key") or a.get("id")) for a in opens}
    except Exception as e:
        error_class.mark_error(e, hide_text=True)  # the store's text can quote what was sent
        raise AgentError(
            "This agent's knowledge couldn't be checked, so it can't be saved right now. Please try again in a moment.",
            status_code=503,
        ) from e
    missing = [cid for cid in ids if cid not in found]
    if missing:
        raise InvalidRequestError(f"Knowledge source(s) not found: {', '.join(missing)}.")


async def _assert_service_account_knowledge(
    connector_ids: Iterable[str], graph_provider: IGraphDBProvider, org_id: str, user_id: str, *, bound: bool,
    licensed: Callable[[], Awaitable[bool]], may_name: Callable[[str], bool] | None = None,
) -> None:
    """A service-account agent may be used by anyone in the organisation, so it may only be
    given sources shared with the whole organisation: no personal connector, and a collection
    only when it is bound to a service account. Without a licence key, an unbound agent
    searches as its creator, so it may only be given the connectors everyone can already see,
    and never a custom source, where who may read is decided item by item.
    A source that is not the organisation's (or no longer exists) is refused too. The run
    applies the same rule. A refusal names a source ``may_name`` refuses by its id."""
    ids = list(dict.fromkeys(connector_ids))
    if not ids:
        return
    try:
        apps = await graph_provider.get_org_apps(org_id, active_only=False, raise_on_error=True, app_ids=ids)
    except Exception as e:
        error_class.mark_error(e, hide_text=True)  # the store's text can quote what was sent
        raise AgentError(
            "This agent's knowledge couldn't be checked, so it can't be saved right now. Please try again in a moment.",
            status_code=503,
        ) from e
    missing = len(ids) - len(apps)
    if missing:
        raise InvalidRequestError(f"{missing} knowledge source(s) of this agent were not found in your organization.")
    kb = Connectors.KNOWLEDGE_BASE.value

    def label(app: dict[str, Any]) -> str:
        # Only the editor's own source is named.
        if app.get("createdBy") != user_id:
            return "one that someone else owns"
        source_id = str(app.get("_key") or app.get("id"))
        if may_name is not None and not may_name(source_id):
            return source_id
        return app.get("name") or source_id

    personal = [
        label(a) for a in apps if a.get("type") != kb and a.get("scope") == ConnectorScope.PERSONAL.value
    ]
    if personal:
        raise InvalidRequestError(
            f"Personal sources ({', '.join(personal)}) can't be attached to an agent that runs as a service account."
        )
    collections = [] if bound else [label(a) for a in apps if a.get("type") == kb]
    if collections:
        raise InvalidRequestError(
            f"Collections ({', '.join(collections)}) can be attached to a service-account agent only when it is "
            "bound to a service account."
        )
    custom = [] if bound else [label(a) for a in apps if is_custom_source_app(a)]
    if custom:
        raise InvalidRequestError(
            f"Custom sources ({', '.join(custom)}) can be attached to a service-account agent only when it is bound "
            "to a service account, because who may read them is decided item by item."
        )
    gated = [] if bound else [
        label(a) for a in apps if a.get("type") != kb and not open_to_everyone(a)
    ]
    if not gated:
        return
    try:
        is_licensed = await licensed()
    except Exception as e:
        raise AgentError(
            "The license couldn't be checked, so this agent can't be saved right now. Please try again in a moment.",
            status_code=503,
        ) from e
    if not is_licensed:
        raise InvalidRequestError(
            f"Without a license key, an agent that isn't bound to a service account searches as its creator, so it "
            f"can use only sources everyone in the organization can see. Remove {', '.join(gated)}, or bind the "
            "agent to a service account."
        )
