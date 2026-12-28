"""Create and update agents. The routes in `app/api/routes/agent.py` only
translate HTTP into `AgentActor` / `AgentSpec` / `AgentPatch`; the rules, the
graph writes and their transaction boundaries live here."""

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from logging import Logger
from typing import TYPE_CHECKING, Any, ClassVar

from fastapi import HTTPException

from app.agents.agent_loop.tool_approvals import agent_credentials_admin_only
from app.agents.agent_tool_confirmation import confirm as confirm_agent_tools
from app.agents.constants.toolset_constants import normalize_app_name
from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.data_processor.permission_sync_gate import (
    permission_sync_licensed,
)
from app.connectors.core.base.data_store.graph_data_store import (
    GraphDataStore,
    ensure_written,
)
from app.modules.agents.caller_policy import get_agent_caller_policy
from app.modules.agents.knowledge_scope import source_reach, team_reach_grows
from app.modules.agents.service.access_validator import AccessValidator
from app.modules.agents.service.builders import (
    SPLIT_PATH_EXPECTED_PARTS,
    _assert_knowledge_sources_exist,
    _assert_mcp_servers_exist,
    _assert_no_personal_mcp_servers,
    _assert_no_personal_toolsets,
    _assert_service_account_knowledge,
    _assert_toolsets_visible,
    _attach_mcp_servers_to_new_agent,
    _attached_personal_instances,
    _attached_personal_toolsets,
    _bind_mcp_attachments_to_instances,
    _checked_api_toolset_tools,
    _checked_service_account_binding,
    _create_knowledge_edges,
    _create_mcp_server_edges,
    _create_skill_edges,
    _create_toolset_edges,
    _finish_removing_old_knowledge,
    _finish_unlinking_old,
    _format_web_search_for_response,
    _in_org,
    _mcp_attachments_unreadable,
    _names_an_instance,
    _parse_default_reasoning_effort,
    _parse_knowledge_sources,
    _parse_mcp_servers,
    _parse_models,
    _parse_skills,
    _parse_toolsets,
    _parse_web_search,
    _read_agent_mcp_attachments,
    _refuse_limit_over_the_cap,
    _remove_knowledge_nodes,
    _remove_mcp_servers,
    _remove_toolsets,
    _resolve_mcp_attachments,
    _rollback_failed,
    _skill_creations,
    _toolset_attachments_unreadable,
    sa_forces_org_sharing,
)
from app.modules.agents.service.errors import (
    AgentChangedError,
    AgentError,
    AgentNotFoundError,
    InvalidRequestError,
    PermissionDeniedError,
)
from app.modules.agents.service.models import (
    AgentActor,
    AgentOrigin,
    AgentPatch,
    AgentSpec,
    ChatProvenance,
    CreatedAgent,
)
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.utils import error_class
from app.utils.logging_fields import log_event
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from app.utils.user_lookup import check_agent_permission_or_503, get_agent_or_503

if TYPE_CHECKING:
    from app.connectors.core.base.data_store.data_store import TransactionStore


# How often a save starts again when another write changed what it was worked out from, or took what it needs.
_SAVE_TRIES = 5

# A save holds the agent for a few statements only, so a later one gets it well within these.
_LOCK_ATTEMPTS = 6
_LOCK_DELAY_SECONDS = 0.05


class _StartAgainError(AgentChangedError):
    """Raised before anything is written: what this save was worked out from has changed, so it is worked out again."""


def _account(agent: dict[str, Any]) -> str:
    """The account the agent searches as; empty when it has none."""
    return str(agent.get("serviceAccountUserId") or "").strip()


def _stored_sources(agent: dict[str, Any]) -> set[tuple[str, str]]:
    """What tells one stored list of sources from another: a save stores them under new keys, and the removal of a
    collection takes its id out of the filters in place."""
    return {(str(k.get("_key")), str(k.get("filters"))) for k in agent.get("knowledge") or [] if isinstance(k, dict)}


@dataclass(frozen=True)
class AgentWriteHooks:
    """What the agents API checks and adds around a save; each may be absent.

    `check_mcp_tools(servers)` refuses MCP tools the build does not let an agent attach, once the servers are bound
    to their instances. `document_fields(org_id, agent_key, stored)` answers the agent document fields the save
    sets besides the service's own (engine settings, role models, run gates, environment, owner team), or raises
    to refuse the save: `stored` is None on a create; on an update it is the agent as stored, read once the caller
    may edit it."""

    check_mcp_tools: Callable[[dict[str, dict[str, Any]]], Awaitable[None]] | None = None
    document_fields: Callable[[str, str, dict[str, Any] | None], Awaitable[dict[str, Any]]] | None = None
    # `keep_hidden_titles(incoming, stored_knowledge)` keeps, on an update, the stored titles of the sources the
    # editor was shown without them (a connector whose access limit does not admit them).
    keep_hidden_titles: Callable[[dict[str, dict[str, Any]], list[Any]], Awaitable[None]] | None = None
    # `knowledge_to_save(incoming, stored_knowledge)` answers the sources the save writes, or raises to refuse it, before
    # they are checked: a caller limited to some knowledge adds only that and drops nothing else. Nothing is stored on a create.
    knowledge_to_save: Callable[
        [dict[str, dict[str, Any]], list[Any]], Awaitable[dict[str, dict[str, Any]]]
    ] | None = None
    # `may_name_source(connector_id)`: whether a refusal may name that knowledge source; it is named by its id otherwise.
    may_name_source: Callable[[str], bool] | None = None
    # `check_sources(incoming, stored_knowledge, by_editor=...)` refuses the sources, folders and records a save adds that the
    # caller cannot open, in the words of one that does not exist. `by_editor`: an editor who is not the owner saves an
    # agent that searches as its service account, so what they add must be theirs to open unless they are an admin.
    check_sources: Callable[..., Awaitable[None]] | None = None
    # `closed_sources(source_ids)`: those the caller cannot open or that do not exist, never told apart.
    closed_sources: Callable[[list[str]], Awaitable[list[str]]] | None = None
    # `check_limits(incoming, stored_knowledge)` refuses, on a service agent, a save that lets it search more of a source
    # the caller cannot open, in the words of one that does not exist.
    check_limits: Callable[[dict[str, dict[str, Any]], list[Any]], Awaitable[None]] | None = None


@dataclass
class _HeldAgent:
    """The transaction that holds the agent while it is saved, or None."""
    transaction: str | None = None
    # The agent as the first try of the save read it: a later try does not take what changed since for its own start.
    first_read: dict[str, Any] | None = None
    # Whether the rollback of that transaction undoes every write of the save, so that nothing is left to remove.
    undone_whole: bool = False
    # Set by a save that confirms the agent's tools: run once the save is committed, and says whether it did.
    confirm_tools: Callable[[], Awaitable[bool]] | None = None


class AgentService:
    spec_model: ClassVar[type[AgentSpec]] = AgentSpec

    def __init__(
        self,
        graph: IGraphDBProvider,
        config: ConfigurationService,
        logger: Logger,
        *,
        admin_check: Callable[..., Awaitable[None]] | None = None,
        hooks: AgentWriteHooks | None = None,
        bind_log_fields: Callable[..., None] | None = None,
        add_log_fields: Callable[..., None] | None = None,
    ) -> None:
        """`admin_check` refuses a caller who does not administer the org; without one, nobody may
        change the service account an agent searches as. `hooks`: see `AgentWriteHooks`.
        `bind_log_fields` and `add_log_fields` put the agent's id and its sharing on the request's
        line, and `bind_log_fields` also on every line logged after it."""
        self._graph = graph
        self._config = config
        self._logger = logger
        self._access = AccessValidator(graph, config, logger)
        self._admin_check_fn = admin_check
        self._hooks = hooks or AgentWriteHooks()
        self._bind_log_fields = bind_log_fields
        self._add_log_fields = add_log_fields

    async def _check_mcp_tools(self, mcp_servers_with_tools: dict[str, dict[str, Any]]) -> None:
        if self._hooks.check_mcp_tools is not None:
            await self._hooks.check_mcp_tools(mcp_servers_with_tools)

    async def _check_sources(
        self, incoming: dict[str, dict[str, Any]], stored_knowledge: list[Any], *, by_editor: bool = False,
    ) -> None:
        if self._hooks.check_sources is not None:
            await self._hooks.check_sources(incoming, stored_knowledge, by_editor=by_editor)

    async def _settled_sources(self, source_ids: list[str], *, keep_closed: bool) -> list[str]:
        """The sources of a service agent for its own rule to check: those the caller can open. The rule words a source
        by what it is, so one they cannot open, or that is gone, gets one answer here: kept as it is (a run leaves out what
        the rule does not allow), or, on a save that makes the rule apply anew, refused."""
        if self._hooks.closed_sources is None or not source_ids:
            return source_ids
        closed = set(await self._hooks.closed_sources(source_ids))
        if closed and not keep_closed:
            raise InvalidRequestError(
                "This agent has a source that is gone or that you can't open, so what it searches as can't be changed. "
                "Remove that source and try again."
            )
        return [cid for cid in source_ids if cid not in closed]

    async def _document_fields(
        self, org_id: str, agent_key: str, stored: dict[str, Any] | None,
    ) -> dict[str, Any]:
        if self._hooks.document_fields is None:
            return {}
        return await self._hooks.document_fields(org_id, agent_key, stored)

    def _bind_log(self, **fields: object) -> None:
        if self._bind_log_fields is not None:
            self._bind_log_fields(**fields)

    def _add_log(self, **fields: object) -> None:
        if self._add_log_fields is not None:
            self._add_log_fields(**fields)

    async def _team_reach_grows(
        self, incoming: dict[str, dict[str, Any]], stored_knowledge: list[Any], org_key: str,
    ) -> bool:
        try:
            return await team_reach_grows(self._graph, incoming, stored_knowledge, org_key)
        except Exception as e:
            error_class.mark_error(e, hide_text=True)  # the store's text can quote what was sent
            raise AgentError(
                "This agent's knowledge couldn't be checked, so it can't be saved right now. Please try again in a moment.",
                status_code=503,
            ) from e

    async def _admin_check(self, **kwargs: str) -> None:
        """`kwargs` (`detail`) go to the check, to say what was refused."""
        if self._admin_check_fn is None:
            raise PermissionDeniedError("choose the service account an agent searches as")
        await self._admin_check_fn(**kwargs)

    async def create(
        self,
        actor: AgentActor,
        spec: AgentSpec,
        *,
        origin: AgentOrigin = "ui",
        provenance: ChatProvenance | None = None,
    ) -> CreatedAgent:
        spec = await self._access.enforce_create(actor, spec, origin)
        created = await self._create_once(actor, spec)
        self._audit_create(created.agent_key, origin, provenance)
        return created

    def _audit_create(
        self, agent_key: str, origin: AgentOrigin, provenance: ChatProvenance | None,
    ) -> None:
        """Ids only, and all of them fields: no name, prompt or handle ever goes in the log. Who created the agent,
        and in which org, are the line's own `user_id` and `org_id`: the request's identity."""
        log_event(
            self._logger, "agent.audit",
            action="create", agent_id=agent_key, created_via=origin,
            source_conversation_id=provenance.conversation_id if provenance else None,
        )

    async def _create_once(
        self,
        actor: AgentActor,
        spec: AgentSpec,
        *,
        extra_fields: Mapping[str, Any] | None = None,
    ) -> CreatedAgent:
        """Write the agent and its attachments. `extra_fields` go on the agent document."""
        graph_provider = self._graph
        logger = self._logger
        user_key = actor.user_key
        org_key = actor.org_id
        user_context = {"userId": actor.user_id, "orgId": actor.org_id}
        time = get_epoch_timestamp_in_ms()

        # Parse and validate models
        raw_models = spec.models
        model_entries, has_reasoning_model = _parse_models(raw_models, logger)
        default_reasoning_effort = _parse_default_reasoning_effort(spec.default_reasoning_effort)

        # Models are optional: an agent created without any models falls back
        # to the organization's default LLM at chat time (see get_llm_for_chat).
        # When models ARE specified, at least one must be a reasoning model so
        # reasoning-effort settings behave predictably.
        if model_entries and not has_reasoning_model:
            raise InvalidRequestError(
                "When models are specified, at least one reasoning model is required."
            )

        # Parse toolsets, knowledge, skills, and MCP servers BEFORE starting transaction
        toolsets_with_tools = _parse_toolsets(spec.toolsets)
        attached_toolsets = (
            await _assert_toolsets_visible(toolsets_with_tools, self._config, org_key, actor.user_id)
            if _names_an_instance(toolsets_with_tools) else {}
        )
        mcp_servers_with_tools = _parse_mcp_servers(spec.mcp_servers)
        attached_mcp_instances = (
            await _assert_mcp_servers_exist(mcp_servers_with_tools, self._config, org_key, actor.user_id)
            if mcp_servers_with_tools else {}
        )
        mcp_servers_with_tools = _bind_mcp_attachments_to_instances(mcp_servers_with_tools, attached_mcp_instances)
        await self._check_mcp_tools(mcp_servers_with_tools)
        knowledge_sources = _parse_knowledge_sources(spec.knowledge)
        if self._hooks.knowledge_to_save is not None:
            knowledge_sources = await self._hooks.knowledge_to_save(knowledge_sources, [])
        await self._check_sources(knowledge_sources, [])
        await _refuse_limit_over_the_cap(knowledge_sources, graph_provider, org_key, logger)
        skill_names = _parse_skills(spec.skills)
        web_search_attachment = _parse_web_search(spec.web_search)

        # Validate shareWithOrg + toolsets combination BEFORE starting transaction
        is_service_account = spec.is_service_account
        service_account_binding = await _checked_service_account_binding(
            spec.service_account_user_id,
            graph_provider,
            org_key,
            is_service_account=is_service_account,
            admin_check=self._admin_check,
        )
        if sa_forces_org_sharing() and is_service_account:
            share_with_org = True
        else:
            share_with_org = spec.share_with_org
        # Other people run a service agent whether or not it is shared with the whole org, and a
        # personal server or action is its owner's alone.
        _assert_no_personal_mcp_servers(
            attached_mcp_instances, shared_with_org=share_with_org, service_account=is_service_account,
        )
        _assert_no_personal_toolsets(attached_toolsets, shared_with_org=share_with_org, service_account=is_service_account)
        if is_service_account:
            await _assert_service_account_knowledge(
                knowledge_sources, graph_provider, org_key, user_context["userId"],
                bound=bool(service_account_binding),
                licensed=lambda: permission_sync_licensed(self._config),
                may_name=self._hooks.may_name_source,
            )
        if not is_service_account or service_account_binding:
            # An unbound service agent takes no collection and no personal connector (checked above).
            await _assert_knowledge_sources_exist(
                knowledge_sources, graph_provider, org_key, user_id=actor.user_id, user_key=user_key,
            )
        api_toolset_tools = await _checked_api_toolset_tools(
            spec.api_toolset_tools, self._config, org_key,
            service_account=is_service_account and get_agent_caller_policy().service_agents_keep_their_own_access(),
        )

        # Create agent document
        agent_key = str(uuid.uuid4())
        self._bind_log(agent_id=agent_key)
        if share_with_org:
            self._add_log(shared_with_org=True)
        agent = {
            "_key": agent_key,
            "name": spec.name.strip(),
            "description": spec.description.strip() or "AI agent for task automation",
            "startMessage": spec.start_message.strip() or "Hello! How can I help you today?",
            "systemPrompt": spec.system_prompt.strip() or "You are a workplace productivity assistant. Help users with their connected work tools.",
            "instructions": spec.instructions.strip() or None,
            "models": model_entries,
            "tags": spec.tags or [],
            "webSearch": web_search_attachment,
            "defaultReasoningEffort": default_reasoning_effort,
            "apiToolsetTools": api_toolset_tools,
            "isActive": True,
            "isServiceAccount": is_service_account,
            "serviceAccountUserId": service_account_binding,
            "sendUserContext": spec.send_user_context,
            "createdBy": user_key,
            "updatedBy": None,
            "createdAtTimestamp": time,
            "updatedAtTimestamp": time,
            "isDeleted": False,
            "orgId": org_key,
            **(extra_fields or {}),
        }
        agent.update(await self._document_fields(org_key, agent_key, None))

        # Everything but the MCP servers is written in one transaction; those are
        # attached after it commits (see _attach_mcp_servers_to_new_agent).
        created_toolsets = []
        failed_toolsets = []
        created_mcp_servers: list[dict[str, Any]] = []
        failed_mcp_servers: list[dict[str, Any]] = []
        created_knowledge = []
        linked_skills: list[str] = []

        async def write_agent(tx_store: "TransactionStore") -> None:
            nonlocal linked_skills
            # A re-run follows a rollback, so it starts from nothing written.
            created_toolsets.clear()
            created_knowledge.clear()
            transaction_id = tx_store.txn

            # Step 1: Create agent node
            ensure_written(await graph_provider.batch_upsert_nodes(_in_org([agent]), CollectionNames.AGENT_INSTANCES.value, transaction=transaction_id), "the agent")

            # Step 2: Create permission edge(s)
            # share_with_org already validated above before starting transaction
            user_permission_edge = {
                "_from": f"{CollectionNames.USERS.value}/{user_key}",
                "_to": f"{CollectionNames.AGENT_INSTANCES.value}/{agent_key}",
                "role": "OWNER",
                "type": "USER",
                "createdAtTimestamp": time,
                "updatedAtTimestamp": time,
            }
            permission_edges = [user_permission_edge]

            # Only create org permission edge if shareWithOrg is explicitly set to True
            if share_with_org:
                org_permission_edge = {
                    "_from": f"{CollectionNames.ORGS.value}/{org_key}",
                    "_to": f"{CollectionNames.AGENT_INSTANCES.value}/{agent_key}",
                    "role": "READER",
                    "type": "ORG",
                    "createdAtTimestamp": time,
                    "updatedAtTimestamp": time,
                }
                permission_edges.append(org_permission_edge)

            ensure_written(await graph_provider.batch_create_edges(permission_edges, CollectionNames.PERMISSION.value, transaction=transaction_id), "the agent's permissions")

            # Step 3: Create toolsets and tools (within same transaction)
            if toolsets_with_tools:
                toolset_mapping = {}
                toolset_nodes = []

                # Prepare toolset nodes
                for entry_key, toolset_data in toolsets_with_tools.items():
                    toolset_name = toolset_data.get("name", entry_key)
                    from app.agents.constants.toolset_constants import (
                        normalize_app_name,
                    )

                    toolset_key = str(uuid.uuid4())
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
                        "userId": actor.user_id,
                        "createdBy": user_key,
                        "createdAtTimestamp": time,
                        "updatedAtTimestamp": time
                    }

                    # Store instanceId in ArangoDB node when provided (admin-created instances)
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

                # Batch create toolset nodes
                if toolset_nodes:
                    ensure_written(await graph_provider.batch_upsert_nodes(_in_org(toolset_nodes), CollectionNames.AGENT_TOOLSETS.value, transaction=transaction_id), "the agent's toolsets")

                # Create agent -> toolset edges
                agent_toolset_edges = [
                    {
                        "_from": f"{CollectionNames.AGENT_INSTANCES.value}/{agent_key}",
                        "_to": f"{CollectionNames.AGENT_TOOLSETS.value}/{toolset_info['key']}",
                        "createdAtTimestamp": time,
                        "updatedAtTimestamp": time,
                    }
                    for toolset_info in toolset_mapping.values()
                ]
                if agent_toolset_edges:
                    ensure_written(await graph_provider.batch_create_edges(agent_toolset_edges, CollectionNames.AGENT_HAS_TOOLSET.value, transaction=transaction_id), "the agent's toolset links")

                # Create tool nodes and edges
                tool_mapping = {}
                tool_nodes = []
                toolset_tool_edges = []

                for toolset_info in toolset_mapping.values():
                    toolset_name = toolset_info["name"]
                    for tool_data in toolset_info["tools"]:
                        tool_name = tool_data["name"]
                        full_name = tool_data["fullName"]
                        description = tool_data.get("description", "")
                        tool_key = str(uuid.uuid4())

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

                        # Create toolset -> tool edge
                        toolset_tool_edges.append({
                            "_from": f"{CollectionNames.AGENT_TOOLSETS.value}/{toolset_info['key']}",
                            "_to": f"{CollectionNames.AGENT_TOOLS.value}/{tool_key}",
                            "createdAtTimestamp": time,
                            "updatedAtTimestamp": time,
                        })

                # Batch create tool nodes
                if tool_nodes:
                    ensure_written(await graph_provider.batch_upsert_nodes(_in_org(tool_nodes), CollectionNames.AGENT_TOOLS.value, transaction=transaction_id), "the agent's tools")

                # Batch create toolset -> tool edges
                if toolset_tool_edges:
                    ensure_written(await graph_provider.batch_create_edges(toolset_tool_edges, CollectionNames.TOOLSET_HAS_TOOL.value, transaction=transaction_id), "the agent's tool links")

                # Build response for created toolsets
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


            # Step 4: Create knowledge sources (within same transaction)
            if knowledge_sources:
                knowledge_mapping = {}
                knowledge_nodes = []

                # Prepare knowledge nodes
                for connector_id, knowledge_data in knowledge_sources.items():
                    knowledge_key = str(uuid.uuid4())
                    filters = knowledge_data["filters"]

                    # Schema expects filters as stringified JSON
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

                # Batch create knowledge nodes
                if knowledge_nodes:
                    ensure_written(await graph_provider.batch_upsert_nodes(_in_org(knowledge_nodes), CollectionNames.AGENT_KNOWLEDGE.value, transaction=transaction_id), "the agent's knowledge sources")

                # Create agent -> knowledge edges
                agent_knowledge_edges = [
                    {
                        "_from": f"{CollectionNames.AGENT_INSTANCES.value}/{agent_key}",
                        "_to": f"{CollectionNames.AGENT_KNOWLEDGE.value}/{knowledge_info['key']}",
                        "createdAtTimestamp": time,
                        "updatedAtTimestamp": time,
                    }
                    for knowledge_info in knowledge_mapping.values()
                ]
                if agent_knowledge_edges:
                    ensure_written(await graph_provider.batch_create_edges(agent_knowledge_edges, CollectionNames.AGENT_HAS_KNOWLEDGE.value, transaction=transaction_id), "the agent's knowledge links")

                # Build response for created knowledge
                created_knowledge.extend(
                    {
                        "connectorId": connector_id,
                        "key": knowledge_info["key"],
                        "filters": knowledge_info["filters"],
                    }
                    for knowledge_info in knowledge_mapping.values()
                )


            # Step 5: Link assigned skills (within same transaction) — mirrors
            # AGENT_HAS_TOOLSET/AGENT_HAS_KNOWLEDGE above but never creates a
            # skill node, only edges to skills that already exist.
            if skill_names:
                linked_skills = await _create_skill_edges(
                    agent_key, skill_names, user_key, graph_provider, logger,
                    transaction=transaction_id,
                )

        # explicit: all-or-nothing on Neo4j too, so a failure leaves no half-made
        # agent and a deadlock on the user or org node re-runs from a clean slate.
        # The helper rolls back on any BaseException, so a cancelled request
        # does not leave the transaction holding its locks until it times out.
        await GraphDataStore(logger, graph_provider).execute_in_transaction(write_agent, explicit=True)

        # Outside the agent's transaction: on Neo4j one failed statement fails the
        # whole transaction, which would turn one bad MCP server into no agent.
        if mcp_servers_with_tools:
            created_mcp_servers, failed_mcp_servers = await _attach_mcp_servers_to_new_agent(
                agent_key, mcp_servers_with_tools, user_context, user_key, graph_provider, logger,
            )

        # Build response. The agent's org is the caller's own: it is stored for the lookups bound to it, not sent back.
        response_agent = {
            **{field: value for field, value in agent.items() if field != "orgId"},
            "toolsets": created_toolsets,
            "mcpServers": created_mcp_servers,
            "knowledge": created_knowledge,
            "skills": [{"name": n} for n in linked_skills],
        }
        response_agent["webSearch"] = _format_web_search_for_response(
            response_agent.get("webSearch"),
        )
        response_agent["createdBy"] = actor.user_id

        return CreatedAgent(
            agent_key=agent_key,
            agent=response_agent,
            warnings=failed_toolsets + failed_mcp_servers,
        )


    async def _before_update_write(
        self, agent: dict[str, Any], agent_id: str, actor: AgentActor, body: dict[str, Any], transaction: str | None = None,
    ) -> None:
        """Runs once an update is validated, before anything of it is written; may consume keys of `body`. `agent` is
        what is stored now. What it writes goes into `transaction`, when there is one: a refused save undoes that."""

    async def _lock_agent(self, agent_id: str) -> str:
        """A transaction that holds the agent's document: another save of the agent that takes it waits until this one
        ends. ArangoDB fails the later one instead of letting it wait, so that one starts again, on what was committed."""
        for attempt in range(_LOCK_ATTEMPTS):
            if attempt:
                await asyncio.sleep(_LOCK_DELAY_SECONDS * 2 ** attempt)
            # explicit: without a real transaction Neo4j holds nothing between two statements
            transaction_id = await self._graph.begin_transaction(
                read=[CollectionNames.AGENT_SKILLS.value],
                write=[
                    CollectionNames.AGENT_INSTANCES.value,
                    CollectionNames.AGENT_HAS_KNOWLEDGE.value,
                    CollectionNames.AGENT_KNOWLEDGE.value,
                    CollectionNames.PERMISSION.value,
                    # A grant written into the agent takes its lock document, which ArangoDB must know of when the transaction begins.
                    CollectionNames.APPS.value,
                    CollectionNames.ORGS.value,
                    CollectionNames.AGENT_HAS_TOOLSET.value,
                    CollectionNames.AGENT_TOOLSETS.value,
                    CollectionNames.TOOLSET_HAS_TOOL.value,
                    CollectionNames.AGENT_HAS_MCP_SERVER.value,
                    CollectionNames.AGENT_MCP_SERVERS.value,
                    CollectionNames.MCP_SERVER_HAS_TOOL.value,
                    CollectionNames.AGENT_TOOLS.value,
                    CollectionNames.AGENT_HAS_SKILL.value,
                ],
                explicit=True,
            )
            try:
                ensure_written(await self._graph.update_node(
                    agent_id, CollectionNames.AGENT_INSTANCES.value,
                    {"updatedAtTimestamp": get_epoch_timestamp_in_ms()}, transaction=transaction_id,
                ), "the agent")
            except BaseException as error:
                try:
                    await self._graph.rollback_transaction(transaction_id)
                except Exception as abort_error:
                    _rollback_failed(self._logger, abort_error)
                if not (isinstance(error, Exception) and self._graph.is_write_conflict(error)):
                    raise
            else:
                return transaction_id
        raise AgentChangedError

    async def update(
        self,
        actor: AgentActor,
        agent_id: str,
        patch: AgentPatch,
    ) -> dict[str, Any]:
        first_read = None
        for attempt in range(1, _SAVE_TRIES + 1):
            held = _HeldAgent(first_read=first_read)
            try:
                return await self._update_once(actor, agent_id, patch, held)
            except _StartAgainError:
                if attempt == _SAVE_TRIES:
                    raise
            except Exception as error:
                # A store may refuse a write that meets another one instead of letting it wait. Nothing of this save is
                # stored then, so it starts again.
                if not (held.undone_whole and self._graph.is_write_conflict(error)):
                    raise
                if attempt == _SAVE_TRIES:
                    raise AgentChangedError from error
                await asyncio.sleep(_LOCK_DELAY_SECONDS * 2 ** attempt)
            first_read = held.first_read
        raise AgentChangedError

    async def _update_once(self, actor: AgentActor, agent_id: str, patch: AgentPatch, held: _HeldAgent) -> dict[str, Any]:
        try:
            result = await self._update(actor, agent_id, patch, held)
            if held.transaction:
                await self._graph.commit_transaction(held.transaction)
        except BaseException:  # a cancelled request too: the agent must not stay locked
            if held.transaction:
                try:
                    await self._graph.rollback_transaction(held.transaction)
                except Exception as abort_error:
                    _rollback_failed(self._logger, abort_error)
            raise
        # The confirmation is kept outside the graph, so a rollback could not give back the one it replaces.
        if held.confirm_tools:
            result["toolsConfirmed"] = await held.confirm_tools()
        return result

    async def _update(
        self, actor: AgentActor, agent_id: str, patch: AgentPatch, held: _HeldAgent,
    ) -> dict[str, Any]:
        """``held``: a save that depends on what the agent is now writes everything in the transaction kept there, so a
        refused one leaves nothing; any other save has one transaction for each part."""
        graph_provider = self._graph
        logger = self._logger
        user_key = actor.user_key
        org_key = actor.org_id
        user_context = {"userId": actor.user_id, "orgId": actor.org_id}
        body = patch.to_update_body()

        # Validate models if provided in update body. An empty array is valid
        # and clears the agent's models, reverting it to the organization's
        # default LLM at chat time. When a non-empty array is provided, at
        # least one entry must be a reasoning model.
        if "models" in body:
            raw_models = body.get("models", [])
            model_entries, has_reasoning_model = _parse_models(raw_models, logger)

            if model_entries and not has_reasoning_model:
                raise InvalidRequestError(
                    "When models are specified, at least one reasoning model is required."
                )

        if "defaultReasoningEffort" in body:
            body["defaultReasoningEffort"] = _parse_default_reasoning_effort(
                body.get("defaultReasoningEffort")
            )

        # Rejecting this after update_agent below would leave the rest of the edit saved.
        toolsets_in_body = _parse_toolsets(body.get("toolsets", [])) if "toolsets" in body else {}
        attached_toolsets = (
            await _assert_toolsets_visible(toolsets_in_body, self._config, org_key, actor.user_id)
            if _names_an_instance(toolsets_in_body) else {}
        )

        # Check permissions first, then fetch full agent data
        perm = await check_agent_permission_or_503(graph_provider, agent_id, user_key, org_key)
        if not perm:
            raise AgentNotFoundError(agent_id)

        if not perm.get("can_edit", False):
            raise PermissionDeniedError("edit this agent (only owner can edit)")

        agent = await get_agent_or_503(graph_provider, agent_id, org_key)
        if not agent:
            raise AgentNotFoundError(agent_id)
        first_read = held.first_read = held.first_read or agent

        agent.update(perm)
        if "knowledge" in body and self._hooks.knowledge_to_save is not None:
            body["knowledge"] = list((await self._hooks.knowledge_to_save(
                _parse_knowledge_sources(body["knowledge"]), agent.get("knowledge") or [],
            )).values())
        body.update(await self._document_fields(org_key, agent_id, agent))

        # Guard: once an agent is marked as a service account it cannot be downgraded.
        # Allowing the reverse would leave orphaned agent-scoped toolset credentials
        # (stored under /services/toolsets/{instanceId}/{agentKey}) with no clear owner
        # and would confuse the toolset-fetching logic on the frontend.
        if "isServiceAccount" in body:
            current_is_sa = bool(agent.get("isServiceAccount", False))
            requested_is_sa = bool(body.get("isServiceAccount", False))
            if current_is_sa and not requested_is_sa:
                raise InvalidRequestError(
                    "A service account agent cannot be converted back to a regular agent."
                )
            if sa_forces_org_sharing() and requested_is_sa and not current_is_sa:
                body["shareWithOrg"] = True

        final_shared = bool(body.get("shareWithOrg", agent.get("shareWithOrg", False)))
        final_service_account = bool(body.get("isServiceAccount", agent.get("isServiceAccount", False)))

        # A service agent searches as its creator until it is bound, and is shared
        # with the whole organisation, so an editor converting someone else's agent
        # would hand everyone the owner's access. Only the owner or an
        # administrator may decide that.
        converting = final_service_account and not agent.get("isServiceAccount")
        if converting and perm.get("user_role") != "OWNER":
            await self._admin_check(
                detail="Only the agent's owner or an administrator can turn it into a service agent.",
            )
        # A conversion shares the agent as a matter of course and is checked above.
        if final_shared and not agent.get("shareWithOrg") and not converting and not perm.get("can_share", False):
            raise PermissionDeniedError("share this agent with the organisation")
        # An unbound service agent searches as its creator, so its sources are
        # searched with the owner's access: changing what it reaches is the
        # owner's or an administrator's call, like converting it.
        if (
            "knowledge" in body
            and agent.get("isServiceAccount")
            and not agent.get("serviceAccountUserId")
            and perm.get("user_role") != "OWNER"
            and source_reach(_parse_knowledge_sources(body.get("knowledge", [])).values())
            != source_reach(agent.get("knowledge") or [])
        ):
            await self._admin_check(
                detail=(
                    "Only the agent's owner or an administrator can change the knowledge "
                    "of a service agent that searches as its creator."
                ),
            )

        # Everyone who uses a service agent runs its tools with its stored credentials, so where only an admin sets
        # those (`agent_credentials_admin_only`), only an admin changes which tools it has. An admin's change also
        # confirms the agent's tools (`agent_tool_confirmation`).
        tools_set_by_admin = False
        if final_service_account and agent_credentials_admin_only() and _changes_tool_list(body, agent):
            await self._admin_check(
                detail="Only an organization admin can change the tools of a service account agent.",
            )
            tools_set_by_admin = True
        elif final_service_account and agent_credentials_admin_only():
            # Unchanged, so nothing to write. Rewriting the attachments from this request's copy, read before an
            # admin's concurrent change commits, would restore the list the admin replaced.
            for field in ("toolsets", "mcpServers", "apiToolsetTools"):
                body.pop(field, None)
        by_editor = bool(
            agent.get("isServiceAccount") and agent.get("serviceAccountUserId") and perm.get("user_role") != "OWNER"
        )
        if "knowledge" in body:
            if final_service_account and self._hooks.check_limits is not None:
                await self._hooks.check_limits(_parse_knowledge_sources(body.get("knowledge", [])), agent.get("knowledge") or [])
            await self._check_sources(
                _parse_knowledge_sources(body.get("knowledge", [])), agent.get("knowledge") or [], by_editor=by_editor,
            )

        # A bound one searches with its account's access. An editor who is neither does not give it more of a team
        # connector: the connector is there for everybody, what is in it is not. After the checks above: a connector this
        # editor has no access to has been answered there, like one that does not exist.
        if "knowledge" in body and by_editor and await self._team_reach_grows(
            _parse_knowledge_sources(body.get("knowledge", [])), agent.get("knowledge") or [], org_key,
        ):
            await self._admin_check(
                detail=(
                    "Only the agent's owner or an administrator can let this service agent search more of a team connector. "
                    "You can add one that you have access to, limited to items you can open."
                ),
            )

        if "serviceAccountUserId" in body:
            body["serviceAccountUserId"] = await _checked_service_account_binding(
                body["serviceAccountUserId"],
                graph_provider,
                org_key,
                is_service_account=final_service_account,
                admin_check=self._admin_check,
                # What the agent is bound to now, so re-saving it unchanged is
                # not a change anyone needs to be an administrator to make.
                current=agent.get("serviceAccountUserId"),
            )
        sharing_turned_on = (final_shared and not agent.get("shareWithOrg")) or (
            final_service_account and not agent.get("isServiceAccount")
        )

        # Rejecting this after update_agent below would leave the rest of the edit saved.
        mcp_servers_with_tools = (
            _parse_mcp_servers(body.get("mcpServers", [])) if "mcpServers" in body else {}
        )
        attached_mcp_instances = (
            await _resolve_mcp_attachments(
                mcp_servers_with_tools, agent, self._config, org_key, actor.user_id,
                read_personal=final_shared or final_service_account, logger=logger,
            )
            if mcp_servers_with_tools else {}
        )
        mcp_servers_with_tools = _bind_mcp_attachments_to_instances(mcp_servers_with_tools, attached_mcp_instances)
        await self._check_mcp_tools(mcp_servers_with_tools)

        if sharing_turned_on and "mcpServers" not in body:
            # An empty list here may only mean the read failed; it would let any server through.
            if agent.get("mcpServersUnavailable"):
                raise _mcp_attachments_unreadable()
            existing_ids = {s["instanceId"] for s in agent.get("mcpServers") or [] if s.get("instanceId")}
            try:
                attached_mcp_instances = await _attached_personal_instances(
                    existing_ids, self._config, org_key,
                ) if existing_ids else {}
            except Exception as e:
                error_class.mark_error(e, hide_text=True)  # the store's text can quote what was sent
                raise _mcp_attachments_unreadable() from e
        _assert_no_personal_mcp_servers(
            attached_mcp_instances, shared_with_org=final_shared, service_account=final_service_account,
        )
        if sharing_turned_on and "toolsets" not in body:
            existing_toolset_ids = {ts["instanceId"] for ts in agent.get("toolsets") or [] if ts.get("instanceId")}
            try:
                attached_toolsets = await _attached_personal_toolsets(
                    existing_toolset_ids, self._config, org_key,
                ) if existing_toolset_ids else {}
            except Exception as e:
                error_class.mark_error(e, hide_text=True)  # the store's text can quote what was sent
                raise _toolset_attachments_unreadable() from e
        _assert_no_personal_toolsets(attached_toolsets, shared_with_org=final_shared, service_account=final_service_account)
        bound = bool(body.get("serviceAccountUserId", agent.get("serviceAccountUserId")))
        if "knowledge" in body and (not final_service_account or bound):
            # An unbound service agent takes no collection and no personal connector (checked below). Only the
            # sources this save adds: one already on the agent was accepted when it was added, so an agent
            # whose source has since gone, or that its editor cannot open, can still be saved, and the source removed.
            stored_knowledge: list[dict[str, Any]] = [
                k for k in agent.get("knowledge") or [] if isinstance(k, dict)  # pyright: ignore[reportUnknownVariableType, reportUnknownMemberType]
            ]
            on_agent = {str(k.get("connectorId") or "").strip() for k in stored_knowledge}
            await _assert_knowledge_sources_exist(
                [cid for cid in _parse_knowledge_sources(body.get("knowledge", [])) if cid not in on_agent],
                graph_provider, org_key, user_id=actor.user_id, user_key=user_key,
            )
        # The knowledge sources are validated before any write: an invalid one is a 400 and a failed lookup a 503, never a
        # save that has already written the rest.
        knowledge_sources = _parse_knowledge_sources(body.get("knowledge", [])) if "knowledge" in body else {}
        if "knowledge" in body:
            await _refuse_limit_over_the_cap(knowledge_sources, graph_provider, org_key, logger)
            if self._hooks.keep_hidden_titles is not None:
                await self._hooks.keep_hidden_titles(knowledge_sources, agent.get("knowledge") or [])

        if final_service_account and ("knowledge" in body or converting or "serviceAccountUserId" in body):
            stored_account = str(agent.get("serviceAccountUserId") or "").strip()
            account = str(body.get("serviceAccountUserId", stored_account) or "").strip()
            applies_anew = converting or account != stored_account
            if "knowledge" not in body:
                checked = [str(k["connectorId"]).strip() for k in agent.get("knowledge") or [] if k.get("connectorId")]
            elif applies_anew:  # with the sources put back above: the editor was not shown them, so did not send them
                checked = list(knowledge_sources)
            else:
                checked = list(_parse_knowledge_sources(body["knowledge"]))
            await _assert_service_account_knowledge(
                await self._settled_sources(checked, keep_closed=not applies_anew),
                graph_provider,
                org_key,
                user_context["userId"],
                bound=bool(account),
                licensed=lambda: permission_sync_licensed(self._config),
                may_name=self._hooks.may_name_source,
            )
        # A service agent that keeps its own access takes only API actions with a shared credential.
        api_actions_as_agent = (
            final_service_account and get_agent_caller_policy().service_agents_keep_their_own_access()
        )
        if "apiToolsetTools" in body or (api_actions_as_agent and not agent.get("isServiceAccount")):
            # Becoming a service account re-checks what is already attached.
            body["apiToolsetTools"] = await _checked_api_toolset_tools(
                body.get("apiToolsetTools", agent.get("apiToolsetTools") or []), self._config,
                org_key, service_account=api_actions_as_agent,
            )

        account_fields = {"isServiceAccount", "serviceAccountUserId"}
        rebinding = "serviceAccountUserId" in body and _account(body) != _account(agent)
        # The checks above hold for the agent as it was read, so it is read again here, where
        # no other save can change it before this one commits.
        current = agent
        # An agent's tools are held too, also an ordinary one's: its conversion was checked against the tools it had.
        names_tools = any(f in body for f in ("toolsets", "mcpServers", "apiToolsetTools"))
        if "knowledge" in body or converting or rebinding or names_tools:
            held.transaction = await self._lock_agent(agent_id)
            held.undone_whole = graph_provider.opens_explicit_transaction(True)
            current = await graph_provider.get_agent(
                agent_id, org_key, transaction=held.transaction, raise_on_error=True,
            )
            if not current or any(
                bool(current.get("isServiceAccount")) != bool(read.get("isServiceAccount"))
                or _account(current) != _account(read)
                or (final_service_account and _stored_sources(current) != _stored_sources(read))
                or ((converting or names_tools) and _stored_tools(current) != _stored_tools(read))
                for read in (agent, first_read)
            ):
                raise AgentChangedError
            # What a limited caller keeps is what the agent has now, not what it had when this save began. The same goes
            # for whether the agent is shared: what may be attached to it, and which link is written, depend on it.
            if (
                "knowledge" in body and self._hooks.knowledge_to_save is not None
                and _stored_sources(current) != _stored_sources(agent)
            ) or bool(current.get("shareWithOrg")) != bool(agent.get("shareWithOrg")):
                raise _StartAgainError

        # After every check, before the first other write.
        await self._before_update_write(current, agent_id, actor, body, held.transaction)

        # What takes the agent away from people is written first and what opens it to more people last, once what they must
        # not see is off it: a save that stops halfway leaves the agent with fewer readers, never with more.
        if "shareWithOrg" in body:
            new_share_with_org = bool(body.get("shareWithOrg", False))
            current_share_with_org = bool(agent.get("shareWithOrg", False))

            if not new_share_with_org and current_share_with_org:
                if sa_forces_org_sharing() and bool(agent.get("isServiceAccount", False)):
                    raise InvalidRequestError(
                        "Cannot disable org-wide sharing for a service account agent. "
                        "Service account agents must always be shared across the organisation."
                    )
                # Turning OFF org sharing: delete the org permission edge. Not
                # delete_edge: ArangoDB's answers False when the delete fails, and the
                # agent stayed shared with the whole org while reporting that it was not.
                await graph_provider.batch_delete_edges(
                    [{
                        "from_id": org_key,
                        "from_collection": CollectionNames.ORGS.value,
                        "to_id": agent_id,
                        "to_collection": CollectionNames.AGENT_INSTANCES.value,
                    }],
                    CollectionNames.PERMISSION.value,
                    transaction=held.transaction,
                )
                self._add_log(shared_with_org=False)


        # Normalize webSearch attachment before persisting
        if "webSearch" in body:
            body["webSearch"] = _parse_web_search(body.get("webSearch"))

        async def write_document(transaction: str | None) -> None:
            # Persist update (use original body to avoid changing storage format)
            # What the agent is and which account it searches as are written only when they change. Saying again what
            # is stored writes nothing: a save that read a plain agent must not turn it back.
            if not await graph_provider.update_agent(
                agent_id, {k: v for k, v in body.items() if k not in account_fields}, user_key, org_key, transaction=transaction,
            ):
                raise HTTPException(status_code=500, detail="Failed to update agent")
            if converting or rebinding:
                ensure_written(await graph_provider.update_node(
                    agent_id, CollectionNames.AGENT_INSTANCES.value,
                    {k: v for k, v in body.items() if k in account_fields}, transaction=transaction,
                ), "the agent's service account")

        if not sharing_turned_on:
            await write_document(held.transaction)

        # Update toolsets if provided in request (even if empty array - means delete all)
        if "toolsets" in body:
            # Parsed and checked before the update above
            toolsets_with_tools = toolsets_in_body

            transaction_id = None
            agent_full_id = f"{CollectionNames.AGENT_INSTANCES.value}/{agent_id}"
            toolset_keys: list[str] = []
            toolset_full_ids: list[str] = []
            all_tool_keys: list[str] = []
            all_tool_full_ids: list[str] = []
            new_toolset_keys: list[str] = []
            new_tool_keys: list[str] = []
            unlinked_old_ids: list[str] = []
            try:
                transaction_id = held.transaction or await graph_provider.begin_transaction(
                    read=[],
                    write=[
                        CollectionNames.AGENT_HAS_TOOLSET.value,
                        CollectionNames.AGENT_TOOLSETS.value,
                        CollectionNames.TOOLSET_HAS_TOOL.value,
                        CollectionNames.AGENT_TOOLS.value
                    ]
                )

                # ========== PHASE 1: GATHER ALL INFORMATION (READ ONLY) ==========

                # Get all toolset edges from agent
                toolset_edges = await graph_provider.get_edges_from_node(
                    agent_full_id,
                    CollectionNames.AGENT_HAS_TOOLSET.value,
                    transaction=transaction_id
                )

                # Extract toolset keys and full IDs
                for edge in toolset_edges:
                    toolset_full_id = edge.get("_to")
                    if toolset_full_id:
                        toolset_full_ids.append(toolset_full_id)
                        parts = toolset_full_id.split("/", 1)
                        if len(parts) == SPLIT_PATH_EXPECTED_PARTS:
                            toolset_keys.append(parts[1])


                # Get all tool edges for each toolset
                for toolset_full_id in toolset_full_ids:
                    tool_edges = await graph_provider.get_edges_from_node(
                        toolset_full_id,
                        CollectionNames.TOOLSET_HAS_TOOL.value,
                        transaction=transaction_id
                    )

                    for edge in tool_edges:
                        tool_full_id = edge.get("_to")
                        if tool_full_id:
                            all_tool_full_ids.append(tool_full_id)
                            parts = tool_full_id.split("/", 1)
                            if len(parts) == SPLIT_PATH_EXPECTED_PARTS:
                                all_tool_keys.append(parts[1])


                # ========== PHASE 2: WRITE THE NEW TOOLSETS ==========

                # New toolsets are written, with their tools, before the old ones are unlinked:
                # on a backend whose rollback does not undo writes (Neo4j without explicit
                # transactions), a failure then leaves the agent with its old toolsets rather
                # than none, and the except block below removes what the failed attempt wrote.
                if toolsets_with_tools:
                    created_toolsets, failed_toolsets = await _create_toolset_edges(
                        agent_id, toolsets_with_tools, user_context, user_key, graph_provider, logger,
                        transaction=transaction_id,
                        written_toolset_keys=new_toolset_keys,
                        written_tool_keys=new_tool_keys,
                    )
                    if failed_toolsets:
                        raise RuntimeError(f"Toolsets could not be attached: {failed_toolsets}")

                # ========== PHASE 3: UNLINK, THEN REMOVE, THE OLD TOOLSETS ==========

                for toolset_full_id in toolset_full_ids:
                    await graph_provider.delete_all_edges_for_node(
                        toolset_full_id,
                        CollectionNames.AGENT_HAS_TOOLSET.value,
                        transaction=transaction_id
                    )
                    unlinked_old_ids.append(toolset_full_id)

                # Nothing links to the old toolsets now; remove them from the leaves up.
                for tool_full_id in all_tool_full_ids:
                    await graph_provider.delete_all_edges_for_node(
                        tool_full_id,
                        CollectionNames.TOOLSET_HAS_TOOL.value,
                        transaction=transaction_id
                    )
                if all_tool_keys:
                    await graph_provider.delete_nodes(
                        all_tool_keys,
                        CollectionNames.AGENT_TOOLS.value,
                        transaction=transaction_id
                    )
                if toolset_keys:
                    await graph_provider.delete_nodes(
                        toolset_keys,
                        CollectionNames.AGENT_TOOLSETS.value,
                        transaction=transaction_id
                    )


                if not held.transaction:
                    await graph_provider.commit_transaction(transaction_id)
                transaction_id = None

            except Exception:
                if transaction_id:
                    held.transaction = None
                    try:
                        await graph_provider.rollback_transaction(transaction_id)
                    except Exception as abort_error:
                        _rollback_failed(logger, abort_error)
                # Before any old toolset is unlinked the agent is still on its old set, so the
                # new writes go. After that the new set is the intended state: keep it.
                if held.undone_whole:
                    pass  # the rollback removed the new writes and gave back the old links
                elif not unlinked_old_ids:
                    if new_toolset_keys or new_tool_keys:
                        await _remove_toolsets(new_toolset_keys, new_tool_keys, graph_provider, logger)
                elif await _finish_unlinking_old(
                    agent_full_id, CollectionNames.AGENT_HAS_TOOLSET.value, toolset_full_ids, unlinked_old_ids,
                    {f"{CollectionNames.AGENT_TOOLSETS.value}/{key}" for key in new_toolset_keys},
                    graph_provider, logger,
                ):
                    await _remove_toolsets(toolset_keys, all_tool_keys, graph_provider, logger)
                raise

        # Update attached MCP servers if provided in request (even if empty array - means detach all).
        # The new servers are written, with their tools, before the old ones are unlinked: on a
        # backend whose rollback does not undo writes (Neo4j without explicit transactions), a
        # failure then leaves the agent with its old servers rather than none, and the except
        # block removes what the failed attempt wrote.
        if "mcpServers" in body:
            transaction_id = None
            agent_full_id = f"{CollectionNames.AGENT_INSTANCES.value}/{agent_id}"
            old_server_keys: list[str] = []
            old_server_ids: list[str] = []
            old_tool_keys: list[str] = []
            new_server_keys: list[str] = []
            new_tool_keys: list[str] = []
            unlinked_old_ids: list[str] = []
            try:
                transaction_id = held.transaction or await graph_provider.begin_transaction(
                    read=[],
                    write=[
                        CollectionNames.AGENT_HAS_MCP_SERVER.value,
                        CollectionNames.AGENT_MCP_SERVERS.value,
                        CollectionNames.MCP_SERVER_HAS_TOOL.value,
                        CollectionNames.AGENT_TOOLS.value
                    ]
                )
                old_server_keys, old_server_ids, old_tool_keys, old_tool_ids = await _read_agent_mcp_attachments(
                    agent_full_id, graph_provider, transaction_id,
                )

                if mcp_servers_with_tools:
                    created_mcp_servers, failed_mcp_servers = await _create_mcp_server_edges(
                        agent_id, mcp_servers_with_tools, user_context, user_key,
                        graph_provider, logger, transaction=transaction_id,
                        written_server_keys=new_server_keys, written_tool_keys=new_tool_keys,
                    )
                    if failed_mcp_servers:
                        raise RuntimeError(f"MCP servers could not be attached: {failed_mcp_servers}")

                for server_id in old_server_ids:
                    await graph_provider.delete_all_edges_for_node(
                        server_id, CollectionNames.AGENT_HAS_MCP_SERVER.value, transaction=transaction_id,
                    )
                    unlinked_old_ids.append(server_id)
                # Nothing links to the old servers now; remove them from the leaves up.
                for tool_id in old_tool_ids:
                    await graph_provider.delete_all_edges_for_node(
                        tool_id, CollectionNames.MCP_SERVER_HAS_TOOL.value, transaction=transaction_id,
                    )
                if old_tool_keys:
                    await graph_provider.delete_nodes(
                        old_tool_keys, CollectionNames.AGENT_TOOLS.value, transaction=transaction_id,
                    )
                if old_server_keys:
                    await graph_provider.delete_nodes(
                        old_server_keys, CollectionNames.AGENT_MCP_SERVERS.value, transaction=transaction_id,
                    )

                if not held.transaction:
                    await graph_provider.commit_transaction(transaction_id)
                transaction_id = None
            except Exception:
                if transaction_id:
                    held.transaction = None
                    try:
                        await graph_provider.rollback_transaction(transaction_id)
                    except Exception as abort_error:
                        _rollback_failed(logger, abort_error)
                # Before any old server is unlinked the agent is still on its old set, so the
                # new writes go. After that the new set is the intended state: keep it.
                if held.undone_whole:
                    pass
                elif not unlinked_old_ids:
                    if new_server_keys or new_tool_keys:
                        await _remove_mcp_servers(new_server_keys, new_tool_keys, graph_provider, logger)
                elif await _finish_unlinking_old(
                    agent_full_id, CollectionNames.AGENT_HAS_MCP_SERVER.value, old_server_ids, unlinked_old_ids,
                    {f"{CollectionNames.AGENT_MCP_SERVERS.value}/{key}" for key in new_server_keys},
                    graph_provider, logger,
                ):
                    await _remove_mcp_servers(old_server_keys, old_tool_keys, graph_provider, logger)
                raise

        # Update knowledge if provided in request (even if empty array - means delete all).
        if "knowledge" in body:
            transaction_id = None
            new_knowledge_keys: list[str] = []
            deleted_old_ids: list[str] = []
            agent_full_id = f"{CollectionNames.AGENT_INSTANCES.value}/{agent_id}"
            knowledge_keys: list[str] = []
            knowledge_full_ids: list[str] = []
            try:
                transaction_id = held.transaction

                # ========== PHASE 1: GATHER ALL INFORMATION (READ ONLY) ==========

                # Get all knowledge edges from agent
                knowledge_edges = await graph_provider.get_edges_from_node(
                    agent_full_id,
                    CollectionNames.AGENT_HAS_KNOWLEDGE.value,
                    transaction=transaction_id
                )

                # Extract knowledge keys and full IDs
                for edge in knowledge_edges:
                    knowledge_full_id = edge.get("_to")
                    if knowledge_full_id:
                        knowledge_full_ids.append(knowledge_full_id)
                        parts = knowledge_full_id.split("/", 1)
                        if len(parts) == SPLIT_PATH_EXPECTED_PARTS:
                            knowledge_keys.append(parts[1])


                # New knowledge is written before the old is removed: on a backend whose
                # rollback does not undo writes (Neo4j without explicit transactions), a
                # failure then leaves the agent with its old knowledge rather than none,
                # and the except block below removes what the failed attempt wrote.
                if knowledge_sources:
                    await _create_knowledge_edges(
                        agent_id, knowledge_sources, user_key, graph_provider, logger,
                        transaction=transaction_id, written_keys=new_knowledge_keys,
                    )

                for knowledge_full_id in knowledge_full_ids:
                    await graph_provider.delete_all_edges_for_node(
                        knowledge_full_id,
                        CollectionNames.AGENT_HAS_KNOWLEDGE.value,
                        transaction=transaction_id
                    )
                    deleted_old_ids.append(knowledge_full_id)

                if knowledge_keys:
                    await graph_provider.delete_nodes(
                        knowledge_keys,
                        CollectionNames.AGENT_KNOWLEDGE.value,
                        transaction=transaction_id
                    )

            except BaseException:  # a cancelled request too: the agent must not stay locked
                if transaction_id:
                    held.transaction = None
                    try:
                        await graph_provider.rollback_transaction(transaction_id)
                    except Exception as abort_error:
                        _rollback_failed(logger, abort_error)
                # Before any old link is removed the agent is still on its old set, so the
                # new writes go. After that the new set is the intended state: keep it.
                if held.undone_whole:
                    pass
                elif not deleted_old_ids:
                    if new_knowledge_keys:
                        await _remove_knowledge_nodes(new_knowledge_keys, graph_provider, logger)
                else:
                    await _finish_removing_old_knowledge(
                        agent_full_id, knowledge_full_ids, knowledge_keys, deleted_old_ids,
                        new_knowledge_keys, graph_provider, logger,
                    )
                raise

        # Update skill assignments if provided in request (even if empty array - means unassign all).
        # Unlike toolsets/knowledge, this never deletes NODES — only this agent's
        # AGENT_HAS_SKILL edges — since skills are owned by the Skills
        # management API, not by whichever agent happens to reference them.
        if "skills" in body:
            skill_names = _parse_skills(body.get("skills", []))
            agent_full_id = f"{CollectionNames.AGENT_INSTANCES.value}/{agent_id}"
            transaction_id = None
            try:
                transaction_id = held.transaction or await graph_provider.begin_transaction(
                    read=[CollectionNames.AGENT_SKILLS.value],
                    write=[CollectionNames.AGENT_HAS_SKILL.value],
                )
                async def read_links() -> list[dict]:
                    return await graph_provider.get_edges_from_node(
                        agent_full_id, CollectionNames.AGENT_HAS_SKILL.value, transaction=transaction_id, raise_on_error=True,
                    )

                linked = await read_links()
                # A link without a generation is told by the creation read before the read that finds it (`_links_creation`).
                legacy = [edge.get("skillName") for edge in linked if not edge.get("toGeneration") and edge.get("skillName")]
                earlier = await _skill_creations(legacy, user_key, graph_provider, transaction=transaction_id) if legacy else {}
                if legacy:
                    linked = await read_links()
                await graph_provider.delete_all_edges_for_node(
                    agent_full_id, CollectionNames.AGENT_HAS_SKILL.value, transaction=transaction_id,
                )
                if skill_names:
                    await _create_skill_edges(
                        agent_id, skill_names, user_key, graph_provider, logger,
                        transaction=transaction_id,
                        already_linked={edge.get("skillName"): edge for edge in linked},
                        earlier_creations=earlier,
                    )
                if not held.transaction:
                    await graph_provider.commit_transaction(transaction_id)
                transaction_id = None
            except Exception:
                if transaction_id:
                    held.transaction = None
                    try:
                        await graph_provider.rollback_transaction(transaction_id)
                    except Exception as abort_error:
                        _rollback_failed(logger, abort_error)
                raise

        async def open_agent(transaction: str | None) -> None:
            await write_document(transaction)
            if final_shared and not agent.get("shareWithOrg"):
                time = get_epoch_timestamp_in_ms()
                org_permission_edge = {
                    "_from": f"{CollectionNames.ORGS.value}/{org_key}",
                    "_to": f"{CollectionNames.AGENT_INSTANCES.value}/{agent_id}",
                    "role": "READER",
                    "type": "ORG",
                    "createdAtTimestamp": time,
                    "updatedAtTimestamp": time,
                }
                ensure_written(await graph_provider.batch_create_edges(
                    [org_permission_edge], CollectionNames.PERMISSION.value, transaction=transaction,
                ), "the agent's permissions")

        if sharing_turned_on:
            # All or nothing, on Neo4j too: a service agent is never left without the share that comes with it.
            if held.transaction:
                await open_agent(held.transaction)
            else:
                await GraphDataStore(logger, graph_provider).execute_in_transaction(
                    lambda tx_store: open_agent(tx_store.txn), explicit=True,
                )
            if final_shared and not agent.get("shareWithOrg"):
                self._add_log(shared_with_org=True)

        if tools_set_by_admin:
            saved_toolsets = list(toolsets_in_body.values()) if "toolsets" in body else agent.get("toolsets")

            async def confirm_tools() -> bool:
                try:
                    await confirm_agent_tools(
                        self._config, org_key, agent_id, actor.user_id, toolsets=saved_toolsets, reason="tool_edit",
                    )
                except Exception as e:
                    # The edit is saved; the tools it added that list people stay held until an admin confirms the
                    # agent. Said apart from the save, since saving the same list again is no change and confirms
                    # nothing.
                    error_class.log_failure(logger, "agent.tools_confirm_failed", e, agent_key=agent_id, include_error_text=False)
                    return False
                return True

            held.confirm_tools = confirm_tools
        return {"status": "success", "message": "Agent updated successfully"}


def _tool_list(toolsets: object, mcp_servers: object, api_tools: object) -> dict[str, frozenset[tuple[str, ...]]]:
    """What an agent's tool fields select, in a form a save and the stored agent share: each toolset's (name,
    instance, tool), each MCP server's (instance, tool) with ``*`` for all its tools, each API action."""
    picked_toolsets: set[tuple[str, ...]] = set()
    for ts in toolsets if isinstance(toolsets, list) else []:
        if not isinstance(ts, dict):
            continue
        # Compared as stored: the toolset edge keeps `normalize_app_name` of the name.
        name, instance = normalize_app_name(str(ts.get("name") or "").strip()), str(ts.get("instanceId") or "")
        names = {str(t.get("name") or "") for t in ts.get("tools") or [] if isinstance(t, dict)} - {""}
        picked_toolsets |= {(name, instance, tool) for tool in names or {""}}
    picked_servers: set[tuple[str, ...]] = set()
    for server in mcp_servers if isinstance(mcp_servers, list) else []:
        if not isinstance(server, dict):
            continue
        instance = str(server.get("instanceId") or "").strip()
        names = {str(t.get("name") or "").strip() for t in server.get("tools") or [] if isinstance(t, dict)} - {""}
        if server.get("allTools") is True:
            names = {"*"}
        picked_servers |= {(instance, tool) for tool in names or {""}}
    actions = {(str(a),) for a in api_tools} if isinstance(api_tools, list) else set()
    return {
        "toolsets": frozenset(picked_toolsets), "mcpServers": frozenset(picked_servers),
        "apiToolsetTools": frozenset(actions),
    }


def _stored_tools(agent: Mapping[str, Any]) -> tuple[object, ...]:
    """The tools a read of the agent found, and whether its MCP servers could be read."""
    found = _tool_list(agent.get("toolsets"), agent.get("mcpServers"), agent.get("apiToolsetTools"))
    return found, bool(agent.get("mcpServersUnavailable"))


def _changes_tool_list(body: Mapping[str, Any], agent: Mapping[str, Any]) -> bool:
    """Whether a save changes the agent's tools; a save that sends them unchanged does not. MCP servers that could
    not be read count as changed."""
    named = [field for field in ("toolsets", "mcpServers", "apiToolsetTools") if field in body]
    if not named:
        return False
    if "mcpServers" in named and agent.get("mcpServersUnavailable"):
        return True
    # The selection the save writes, not the raw request: an entry the parsers drop (an MCP server without a
    # name) detaches what it names, so it must not compare as unchanged.
    sent = _tool_list(
        list(_parse_toolsets(body.get("toolsets") or []).values()),
        [{**server, "instanceId": key} for key, server in _parse_mcp_servers(body.get("mcpServers") or []).items()],
        body.get("apiToolsetTools"),
    )
    stored = _tool_list(agent.get("toolsets"), agent.get("mcpServers"), agent.get("apiToolsetTools"))
    return any(sent[field] != stored[field] for field in named)
