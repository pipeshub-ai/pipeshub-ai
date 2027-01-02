"""
Agent API Routes
Handles agent instances, templates, chat, and permissions using graph-based architecture
"""

import asyncio
import copy
import json
import logging
import time
import uuid
from collections.abc import AsyncGenerator, Mapping
from contextlib import aclosing
from dataclasses import replace
from logging import Logger
from typing import TYPE_CHECKING, Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from app import platform_events
from app.agents.agent_credentials import revoke_agent_credentials
from app.agents.agent_environment import AgentEnvironmentRefused, agent_environment
from app.agents.agent_gates import (
    GATED_AGENT_NEEDS_HARNESS,
    AgentGatesRefused,
    agent_gates,
    stored_agent_gates,
)
from app.agents.agent_loop.cancellation.validation import validate_run_id
from app.agents.agent_loop.error_classification import classify_exception
from app.agents.agent_loop.node_features import chat_features
from app.agents.agent_loop.prompt_cache.principal import cache_principal
from app.agents.agent_loop.protocol import resolve_protocol
from app.agents.agent_loop.protocol.stream_collector import (
    collect_stream_outcome,
    error_status,
)
from app.agents.agent_loop.skills.graph_store import SkillVisibility
from app.agents.agent_loop.stream_bridge import run_agent_loop_stream
from app.agents.agent_loop.turn_log import log_turn_end
from app.agents.capability_sync import CapabilitySync
from app.agents.chat_modes.custom_instructions import resolve_custom_instructions
from app.agents.chat_modes.policy import AgentCapabilities, resolve_agent_policy
from app.agents.chat_modes.private_mode import (
    AGENTS_OFF_CODE,
    AGENTS_OFF_MESSAGE,
    ChatProfile,
    budget_for_model,
    chat_profile,
)
from app.agents.engine_settings import (
    AgentEngineSettings,
    EngineSettingsRefused,
    agent_engine_settings,
)
from app.agents.openapi.service import connected_tool_refs
from app.agents.openapi.store import ApiToolsetStore
from app.agents.portable import (
    ImportCatalog,
    ImportPlan,
    check_drafted_tools,
    excluded_of,
    plan_import,
    portable_agent,
    unlinked_skills,
)
from app.agents.registry.toolset_registry import ToolsetRegistry
from app.agents.role_models import RoleModel, RoleModelsRefused, agent_role_models
from app.agents.run_definition import (
    ASSISTANT_AGENT_KEY,
    AgentRunDefinition,
    signed_in_first,
)
from app.agents.versions import (
    REPLACED_SKILLS_FIELD,
    AgentVersion,
    AgentVersionConflict,
    AgentVersionStore,
    VersionSource,
    agent_definition,
    pinned_agent,
    without_replaced_skills,
)
from app.api.agent_knowledge_limit import (
    hide_sources_outside_connection,
    knowledge_to_save,
)
from app.api.connection_limit import (
    connector_outside_connection,
    connectors_inside_connection,
)
from app.api.middlewares.admin_gate import require_admin_caller
from app.api.middlewares.auth import (
    confirmed_role,
    connection_limit,
    is_request_admin,
    may_receive_measurement_frames,
    require_scopes,
    require_service_token,
)
from app.api.middlewares.caller_role import CallerRoleStatus, fetch_caller_role
from app.api.middlewares.identified_caller import (
    refuse_unidentified_caller,
    require_identified_caller,
    require_live_person,
)
from app.api.middlewares.request_log import (
    add_request_log_fields,
    bind_request_log_fields,
    mark_request_failure,
    path_log_fields,
)
from app.api.middlewares.token_policy import is_service_token, token_lacks_scope
from app.api.routes.chatbot import (
    get_graph_provider,
    get_llm_for_chat,
    get_run_cancellation_registry,
    load_entity_vector_store,
    load_system_prompts,
    resolved_turn_or_401,
    send_user_info_param,
)
from app.api.routes.control_plane_directory import directory_events, owner_team_from
from app.config.ai_models.display import model_display_name
from app.config.configuration_service import (
    ConfigStoreUnavailable,
    ConfigurationService,
)
from app.config.constants.ai_models import (
    validate_reasoning_effort,
)
from app.config.constants.arangodb import CollectionNames, Connectors
from app.config.constants.http_status_code import HttpStatusCode
from app.config.constants.service import OAuthScopes, TokenScopes, config_node_constants
from app.connectors.core.base.data_processor.permission_sync_gate import (
    permission_sync_licensed,
)
from app.connectors.core.registry.connector_builder import ConnectorScope
from app.control_plane.directory.owner_team import OwnerTeamRefused
from app.core.org_context import bound_org_id, current_org_id
from app.harness.agent_deletion import agent_deletion_state
from app.harness.agent_names import MAX_AGENT_KEYS, agent_names, latest_versions
from app.harness.credentials.sources import configured_llm_entries
from app.harness.knowledge.service import KnowledgePublications
from app.harness.legacy.resolved_request import (
    bind_resolved_stages,
    bound_installations,
    release_resolved_stages,
    with_resolved_stages,
)
from app.harness.run_policy.select import engine_profiles
from app.modules.agents.caller_policy import get_agent_caller_policy, guard_agent_route
from app.modules.agents.capability_summary import (
    PARTLY_SHARED_KEY,
    fetch_connector_configs,
)
from app.modules.agents.knowledge_scope import (
    NO_KB_SELECTED_FILTER,
    KnowledgeCheck,
    admit_caller_project_collections,
    hide_closed_own_collections,
    hide_gone_nodes,
    hide_limited_names,
    hide_names_the_viewer_cannot_open,
    keep_gone_nodes,
    keep_hidden_titles,
    limits_widened_unseen,
    project_files_knowledge,
    resolve_agent_filters,
    service_account_knowledge,
    sources_not_open_to,
    with_current_limits,
)
from app.modules.agents.qna.router import (
    RouteDecision,  # noqa: F401 - re-exported for backward-compat imports (see below)
)
from app.modules.agents.qna.router import (
    build_capability_context as _build_agent_capability_context,  # noqa: F401
)
from app.modules.agents.qna.router import (
    build_prior_routing_messages as _build_prior_routing_messages,  # noqa: F401
)
from app.modules.retrieval.filter_schema import validate_request_filters
from app.modules.retrieval.selection_scope import (
    CONNECTION_LIMIT_TOO_LARGE_MESSAGE,
    SelectionNotReadyError,
    SelectionTooLargeError,
    connection_coverage,
    has_selection,
    prepare_turn_scope,
    selection_error,
    within_connection,
)
from app.modules.retrieval.turn_filters import (
    TURN_TIME_RANGE_KEY,
    request_turn_time_range,
    validate_turn_dates,
)
from app.modules.transformers.blob_storage import (
    BlobStorage,  # noqa: F401 - re-exported, see above
)
from app.schedules.firing import scheduled_turn
from app.schema.node_validator import SchemaValidationError
from app.services.featureflag.platform_settings import (
    is_agent_harness_on,
    response_language,
)
from app.services.graph_db.common.grant_locks import LOCK_COLLECTIONS
from app.services.graph_db.common.utils import (
    AGENT_ENGINE_FIELDS,
    AGENT_ENGINE_PROFILE_FIELD,
    AGENT_ENVIRONMENT_FIELD,
    AGENT_GATES_FIELD,
    AGENT_MODEL_ACCOUNT_FIELD,
    AGENT_OWNER_TEAM_FIELD,
    AGENT_ROLE_MODELS_FIELD,
    decode_agent_json_fields,
    encode_agent_json_fields,
)
from app.services.graph_db.interface.graph_db_provider import (
    AGENT_BOUND_FILTER_KEYS,
    CONNECTION_BOUND_FILTER_KEYS,
    PROJECT_BOUND_FILTER_KEYS,
    SELECTION_APPS_FILTER_KEY,
    STRICT_SCOPE_FILTER_KEY,
    IGraphDBProvider,
)
from app.services.model_identity.boundary import principal_from_request_user
from app.services.model_identity.runtime import assert_identity_allowed, call_scope
from app.services.model_identity.workload import Workload
from app.services.vector_db.symbol_unit_kind import (
    NOT_READY_MESSAGE as SCOPE_NOT_READY_MESSAGE,
)
from app.services.vector_db.symbol_unit_kind import is_backfilled as symbol_units_marked
from app.utils import error_class
from app.utils.aimodels import (
    model_custom_reasoning_effort,
    model_default_reasoning_effort,
)
from app.utils.attachment_utils import (
    keep_accessible_attachments,
    resolve_attachments,  # noqa: F401 - re-exported, see above
)
from app.utils.email_domain import domain_from_email
from app.utils.encryption.encryption_service import SecretUnavailable
from app.utils.llm import LLM_MISSING_FOR_CHAT, LLMNotConfiguredError
from app.utils.logging_fields import log_event
from app.utils.stage_timer import StageTimer
from app.utils.store_deadline import store_deadline
from app.utils.time_conversion import UserTimeZone, get_epoch_timestamp_in_ms
from app.utils.user_lookup import (
    await_or_503,
    check_agent_permission_or_503,
    get_agent_or_503,
    get_caller_user,
    get_org_or_503,
    get_template_or_503,
    get_user_or_503,
)
from app.utils.user_messages import DATABASE_UNREACHABLE, action_failed
from app.web.config import resolve_web_search, web_search_switched_off

if TYPE_CHECKING:
    from app.harness.assembly.descriptor_pins import ToolDescriptors
    from app.harness.mcp_hub.run_pinning import McpRunPinning

from app.agents.agent_loop.tool_approvals import agent_credentials_admin_only
from app.modules.agents.chat_extension import get_chat_extension
from app.modules.agents.context.named_sources import picked_source_ids
from app.modules.agents.context.told_files import picked_file_ids
from app.modules.agents.readiness import (
    AgentReadiness,
    compute_agent_readiness,
)
from app.modules.agents.service.agent_service import AgentService, AgentWriteHooks
from app.modules.agents.service.builders import (  # noqa: F401 - moved; re-exported for existing importers
    _SUPPORTED_WEB_SEARCH_PROVIDERS,
    MAX_MCP_SERVERS_PER_AGENT,
    MAX_TOOLS_PER_MCP_SERVER,
    SPLIT_PATH_EXPECTED_PARTS,
    _assert_mcp_servers_exist,
    _assert_no_personal_mcp_servers,
    _assert_no_personal_toolsets,
    _assert_service_account_knowledge,
    _assert_toolsets_visible,
    _attached_personal_instances,
    _attached_personal_toolsets,
    _bind_mcp_attachments_to_instances,
    _checked_api_toolset_tools,
    _checked_service_account_binding,
    _cleanup_failed,
    _create_knowledge_edges,
    _create_mcp_server_edges,
    _create_skill_edges,
    _create_toolset_edges,
    _finish_removing_old_knowledge,
    _format_web_search_for_response,
    _is_live_identity,
    _mcp_servers_for_chat,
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
    _resolve_mcp_attachments,
    _resolve_service_account_binding,
    _rollback_failed,
    _toolset_attachments_unreadable,
    _validate_required_fields,
    sa_forces_org_sharing,
)
from app.modules.agents.service.errors import (
    AgentError,
    AgentNotFoundError,
    InvalidRequestError,
    PermissionDeniedError,
)
from app.modules.agents.service.models import (
    AgentActor,
    AgentOrigin,
    AgentPatch,
    ChatProvenance,
)
from app.utils.error_class import error_text

_log = logging.getLogger(__name__)

# `RouteDecision`/`_build_agent_capability_context`/`_build_prior_routing_messages`/
# `BlobStorage`/`resolve_attachments` moved to `app.modules.agents.qna.router`
# (Phase 7 of the agent-loop migration, so the new agent-loop auto-router
# shares one classification implementation with this route). Re-exported
# here, unused, purely so existing `from app.api.routes.agent import ...`
# call sites and test patches keep working — see Phase 9's test-migration
# plan for retiring these once the affected tests are updated to import
# from the new module directly.

router = APIRouter()

# The CRUD routes' ids on every line of the request, its own line included. Per route: the chat routes share this
# router, and the assistant's chat names `agentIdPlaceholder`.
_AGENT_ID_LOG = Depends(path_log_fields(agent_id="agent_id"))
_TEMPLATE_ID_LOG = Depends(path_log_fields(template_id="template_id"))


def _resolve_protocol(chat_query: "ChatQuery", request: Request) -> str:
    """Negotiate the SSE wire protocol for `chat_stream` — see
    `app.agents.agent_loop.protocol.resolve_protocol` (shared with
    `chatbot.py::askAIStream` so both `/chat/stream`-shaped routes
    negotiate identically)."""
    return resolve_protocol(chat_query.protocol, request)


# Constants


def _parse_agent_capabilities(raw: dict[str, Any] | None) -> AgentCapabilities:
    """Parse the raw ``agentCapabilities`` dict into a typed dataclass.

    Unknown keys are silently ignored; missing booleans default to ``True``
    (capability enabled) so the absence of a field never disables tools.
    """
    if not raw or not isinstance(raw, dict):
        return AgentCapabilities()
    return AgentCapabilities(
        internal_search=bool(raw.get("internalSearch", True)),
        web_search=bool(raw.get("webSearch", True)),
        deep_search=bool(raw.get("deepSearch", False)),
        actions=bool(raw.get("actions", True)),
    )


def _turn_tool_attachments(
    agent: dict[str, Any],
    caps: AgentCapabilities,
    *,
    actions_enabled: bool,
    mcp_enabled: bool,
    tools: list[str] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """The toolsets, MCP servers and API toolset operations a turn may load.

    Each source passes three gates, and every gate only removes: the org's flag
    (`ENABLE_ACTIONS`, `ENABLE_MCP`), the turn's Actions switch (`agentCapabilities.actions`,
    which covers toolsets, API toolsets and MCP servers), then the turn's `tools` selection
    (None keeps everything attached).
    Nothing a request sends can add a tool the agent does not have attached.
    """
    use_actions = actions_enabled and caps.actions
    toolsets = agent.get("toolsets", []) if use_actions else []
    if tools is not None:
        wanted = set(tools)
        narrowed = []
        for toolset in toolsets:
            kept = [tool for tool in toolset.get("tools", []) if tool.get("fullName") in wanted]
            if kept:
                narrowed.append({**toolset, "tools": kept})
        toolsets = narrowed
    mcp_servers = _mcp_servers_for_chat(
        agent.get("mcpServers") or [], set(tools) if tools is not None else None,
    ) if mcp_enabled and caps.actions else []
    api_tools = _api_toolset_tools_for_chat(agent.get("apiToolsetTools") or [], tools) if use_actions else []
    return toolsets, mcp_servers, api_tools

# ============================================================================
# Request Models
# ============================================================================

class ChatQuery(BaseModel):
    query: str
    limit: int | None = 50
    previousConversations: list[dict] = []
    # What the conversation so far read (FG2): its messages' labels joined by Node; absent, nobody vouches for it.
    historyLabel: dict[str, Any] | None = None
    # The records the answers in it used (`recordIds`) and whether they are all named (`complete`); absent, not known.
    sourcesGiven: dict[str, Any] | None = None
    # The turn is given none of the chat's earlier turns, though it has some: nor is it told of their files (`told_files`).
    thisRunFilesOnly: bool = False
    # What the asker brought with this question: the ids of what they named with @ and of the files they attached.
    askerSources: list[str] | None = None
    quickMode: bool = False
    filters: dict[str, Any] | None = None
    retrievalMode: str | None = "HYBRID"
    systemPrompt: str | None = None
    instructions: str | None = None
    tools: list[str] | None = None
    chatMode: str | None = "auto"
    modelKey: str | None = None
    modelName: str | None = None
    # "none" | "low" | "medium" | "high" | "max" — forwarded to the LLM factory's
    # reasoning_effort param; absent/None means no explicit override (the LLM
    # factory applies DEFAULT_REASONING_EFFORT for reasoning-capable models).
    reasoningEffort: str | None = None
    timezone: UserTimeZone = None
    currentTime: str | None = None
    conversationId: str | None = None
    # Author-set instructions from the Project this conversation is linked
    # to (Node `ProjectService.buildContext`). Additive — rendered as its
    # own prompt section, never merged into the agent's system_prompt/
    # instructions, so a real Agent Builder agent's identity is untouched.
    projectInstructions: str | None = Field(default=None, max_length=8000)
    # The project those instructions came from (Node `applyProjectScope`): an
    # answer given them is labelled with it, so only people who can open the
    # project read that answer.
    projectId: str | None = None
    # Accepted so existing clients keep working, and ignored: a run's identity
    # is the authenticated caller's own record, never a name or email in the body.
    callerDisplayName: str | None = None
    callerEmail: str | None = None
    attachments: list[dict[str, Any]] = []
    # AG-UI protocol negotiation (see the migration plan) — Node.js sets
    # AG-UI is the only supported SSE wire protocol. This field is
    # accepted but ignored — `resolve_protocol` always returns "agui".
    protocol: str | None = None
    # Per-request capability toggles — allow the user to narrow what the
    # agent uses for a single session. Capabilities only narrow, never
    # expand: an agent without web search configured stays without it even
    # if agentCapabilities.webSearch=True.
    agentCapabilities: dict[str, Any] | None = None
    # TEMPORARY token-savings experiment — see `RecordIdShortener` in
    # `utils/chat_helpers.py`. Opt-in and disabled by default: short "R<n>"
    # labels are only valid for the request that minted them, so callers
    # that rely on record ids surviving across turns should leave this off.
    enableRecordIdShortening: bool = False
    # Opt-in measurement surface for evaluation clients: streams CUSTOM
    # `retrieval_context` frames naming the records and blocks that reached
    # the model, plus a `run_usage` frame. No effect on the answer.
    includeRetrievalContext: bool = False
    # "short": a search waits at most `KEYWORD_SEARCH_SHORT_WAIT_SECS` for the
    # keyword (grep) pattern match once its semantic results are in, and keeps
    # what it found by then. For callers that would rather answer sooner, such
    # as agents calling chat over MCP. Ignored under HIGH_ACCURACY_MODE.
    # Absent or "full": waits for all of it, as before.
    keywordSearchBudget: Literal["short", "full"] | None = None
    # Experiment: "summary" searches a code file by its record-summary point alone (no per-symbol
    # points); other records are searched as usual. Absent or "units": every point, as before.
    codeVectorScope: Literal["units", "summary"] | None = None
    # The turn's date bounds on the source's own created / last-updated date ("YYYY-MM-DD" or an ISO 8601
    # datetime with an offset): the prefetch, `search`, the timeline search and `find_records` stay inside
    # them (`TURN_TIME_RANGE_KEY`).
    createdAfter: str | None = Field(default=None, max_length=64)
    createdBefore: str | None = Field(default=None, max_length=64)
    modifiedAfter: str | None = Field(default=None, max_length=64)
    modifiedBefore: str | None = Field(default=None, max_length=64)
    # Stop Generation: client-generated UUID identifying this run, so a
    # later `POST /chat/cancel {runId}` (`chatbot.py` — one endpoint for
    # both assistant and agent runs) can target it.
    runId: str | None = None
    # The chat's ACL version from Node (always present on Node requests).
    # Keys the chat-content access cache; absent means "do not cache".
    aclVersion: int | None = None
    # Set by Node for a project-scoped chat (see `applyProjectScope`,
    # project-context.ts). Threaded into `filters["strictScope"]` below —
    # see `ChatQuery.strictScope` in chatbot.py for the full rationale.
    strictScope: bool = False
    # The person's answer to an approval card (`tool_approvals`): `{approvalId, decision, remember}`.
    toolApproval: dict[str, Any] | None = None
    # Set by Node for a project-scoped chat whose turn selects below app level:
    # the project's own sources (`{"apps": [...]}`), which the selected record
    # groups, folders and records must lie in. Node builds it from the project and
    # never copies it from the client's request. It only narrows the turn: a body
    # that names other sources, or leaves it out, reaches no record beyond the
    # identity the turn retrieves as, as in a chat outside any project. That is the
    # caller, except for a service-account agent, which retrieves as its bound
    # account, else its creator.
    allowedFilters: dict[str, Any] | None = None

    _validate_reasoning_effort = field_validator("reasoningEffort")(validate_reasoning_effort)
    _validate_run_id = field_validator("runId")(validate_run_id)
    _validate_filters = field_validator("filters")(validate_request_filters)
    _validate_turn_dates = model_validator(mode="after")(validate_turn_dates)


# ============================================================================
# Custom Exceptions
# ============================================================================
class AgentTemplateNotFoundError(AgentError):
    """Agent template not found"""
    def __init__(self, template_id: str) -> None:
        # The argument stays for the callers; the detail leaves it out, as it may match nothing.
        super().__init__(
            detail="Agent template not found or you don't have access to it",
            status_code=404
        )


# The documents a request's own values are written into: a schema rejection there is the caller's mistake. Anywhere
# else (permission edges, toolset and tool nodes) it is a document we built, so our own drift.
_CALLER_DOCUMENTS = frozenset({CollectionNames.AGENT_INSTANCES.value, CollectionNames.AGENT_TEMPLATES.value})


def _route_failure(request: Request, e: BaseException, action: str, *, writes_body: bool = False) -> HTTPException:
    """The HTTPException a route raises ``from e`` when it fails: 400 when the store refused the caller's values (a
    schema rejection of an agent or template document on a route that ``writes_body`` into it, or a cause classed
    ``bad_request``, such as a database data error), else 500. A clone writes only what we stored, so its rejection
    is our drift. The request's line classes it by ``e`` and keeps the store's text off it. A JSON decode error or
    an upstream 4xx in the chain would also be a 400; none reaches these routes (the body is parsed by
    ``_parse_request_body``). Every schema rejection is counted: one of a field we compute is our drift."""
    rejection = error_class.chain_link(e, SchemaValidationError)
    if rejection is not None:
        platform_events.emit("graph.write.rejected", collection=rejection.collection)
        refused = writes_body and rejection.collection in _CALLER_DOCUMENTS
    else:
        refused = error_class.classify_error(e) == "bad_request"
    http_exc = HTTPException(status_code=400 if refused else 500, detail=action_failed(action))
    mark_request_failure(request, http_exc, reason="schema_rejected" if rejection is not None else None,
                         include_error_text=False)
    return http_exc

# ============================================================================
# Helper Functions
# ============================================================================

async def get_services(request: Request) -> dict[str, Any]:
    """Get all required services from container.

    Deliberately resolves no LLM: listing, reading and templating agents never
    use one, and requiring it here made every agent route a 500 until a model
    was configured. Routes that need a model resolve it themselves
    (get_llm_for_chat) and raise LLMNotConfiguredError there.
    """
    container = request.app.container

    retrieval_service = await container.retrieval_service()
    graph_provider = await container.graph_provider()
    config_service = container.config_service()
    logger = container.logger()

    return {
        "retrieval_service": retrieval_service,
        "graph_provider": graph_provider,
        "config_service": config_service,
        "logger": logger,
        "capability_sync": CapabilitySync(config_service),
    }


async def _sync_agent(services: dict[str, Any], org_key: str, agent_key: str) -> None:
    """CPD-7's dual write after an agent's edges changed; a services dict without the notifier syncs nothing."""
    sync = services.get("capability_sync")
    if isinstance(sync, CapabilitySync):
        await sync.agent(org_key, agent_key)


def _get_user_context(request: Request) -> dict[str, Any]:
    """Extract user context from request"""
    user = getattr(request.state, "user", {})
    user_id = user.get("userId")
    org_id = user.get("orgId")

    if not user_id or not org_id:
        raise HTTPException(
            status_code=401,
            detail="Authentication required. Please provide valid credentials."
        )

    return {
        "userId": user_id,
        "orgId": org_id,
        "email": user.get("email"),
        "domain": domain_from_email(user.get("email")),
        "isServiceAccount": bool(user.get("isServiceAccount", False)),
        "isScopedToken": is_service_token(user),
        "principalKind": user.get("principalKind"),
        "sendUserInfo": send_user_info_param(request),
    }


_require_live_person = require_live_person


def _apply_user_context_gate(user_info: dict[str, Any], *, enabled: bool) -> None:
    """When disabled, omit name/email/org from the agent system prompt."""
    if not enabled:
        user_info["sendUserInfo"] = False



async def _get_user_document(
    user_id: str, graph_provider: IGraphDBProvider, logger: Logger, *, org_id: str | None = None
) -> dict[str, Any]:
    """Get user document with validation; with ``org_id``, only a user of that organization"""
    try:
        user = await get_user_or_503(graph_provider, user_id, org_id=org_id)
        if not user or not isinstance(user, dict):
            raise HTTPException(status_code=404, detail="User not found")

        # Validate required fields
        if not user.get("email", "").strip():
            raise HTTPException(status_code=400, detail="User email is missing")

        return user
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail="Failed to retrieve user information") from e


async def _get_org_info(user_info: dict[str, Any], graph_provider: IGraphDBProvider, logger: Logger) -> dict[str, Any]:
    """Get organization information with validation"""
    try:
        org_doc = await get_org_or_503(graph_provider, user_info["orgId"])
        if not org_doc or not isinstance(org_doc, dict):
            raise HTTPException(status_code=404, detail="Organization not found")

        # Validate account type
        raw_account_type = str(org_doc.get("accountType", "")).lower()
        if raw_account_type not in ["enterprise", "individual"]:
            raise HTTPException(status_code=400, detail="Invalid organization account type")

        return {
            "orgId": user_info["orgId"],
            "accountType": raw_account_type,
            "name": org_doc.get("name") or "",
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching organization info: {error_text(e)}")
        raise HTTPException(status_code=500, detail="Failed to retrieve organization information") from e


async def _enrich_user_info(user_info: dict[str, Any], user_doc: dict[str, Any]) -> dict[str, Any]:
    """Enrich user info with document data"""
    enriched = user_info.copy()
    enriched["userEmail"] = user_doc.get("email", "").strip()
    enriched["_key"] = user_doc.get("_key")

    # Add name fields if available
    for field in ["fullName", "firstName", "lastName", "displayName"]:
        if user_doc.get(field):
            enriched[field] = user_doc[field]

    return enriched


async def _owner_user_id(agent: dict[str, Any], graph_provider: IGraphDBProvider) -> str | None:
    """The agent creator's user id (``createdBy`` is a graph key); None when the agent names no creator or the creator is gone.
    A read the store could not answer is a 503, as for the agent read on the same route."""
    creator_key = agent.get("createdBy")
    if not creator_key:
        return None
    creator = await await_or_503(graph_provider.get_document(str(creator_key), CollectionNames.USERS.value, raise_on_error=True))
    user_id = (creator or {}).get("userId")
    return user_id if isinstance(user_id, str) and user_id else None


async def _only_an_administrator_may_bind(
    request: Request,
    config_service: ConfigurationService,
    detail: str = "Only an administrator can choose the service account an agent searches as.",
) -> None:
    """Refuse a change of binding from anyone who does not administer the org.

    Binding is how an administrator decides what a shared agent may read: the
    account's reach is whatever they granted it, usually by putting it in
    groups. Without this check any signed-in member could point an agent they
    own at any service account in the organisation and ask questions with that
    account's reach, and because a service agent is shared with everyone
    (`sa_forces_org_sharing`), so could every colleague after them. The screen
    that lists these accounts and the one that puts them in groups are both
    administrator-only already; this is the same rule on the route that spends
    what those screens grant.

    The role is the live one Node reports for the caller's own credentials,
    never a flag read off the request. No answer from Node is the sign-in 503
    rather than a refusal: "you are not an administrator" is the wrong thing to
    tell an administrator whose edit failed because a lookup timed out.
    """
    if not confirmed_role(await fetch_caller_role(request, config_service)).is_admin:
        raise HTTPException(status_code=HttpStatusCode.FORBIDDEN.value, detail=detail)


_AGENT_IDENTITY_GONE = {
    "creator": (
        "This agent's creator has been removed or switched off, so it can't search its knowledge. "
        "An administrator needs to bind it to a service account."
    ),
    "switched off": (
        "This agent is bound to a service account that has been switched off. Switch it back on, "
        "or point the agent at another one."
    ),
    "deleted": (
        "This agent is bound to a service account that has been deleted. An administrator needs "
        "to point it at another one."
    ),
    "not service": (
        "This agent is bound to something that is no longer a service account. An administrator "
        "needs to point it at one again."
    ),
}


async def _service_agent_knowledge_user_id(
    agent: dict[str, Any],
    graph_provider: IGraphDBProvider,
    logger: Logger,
    caller_org_id: str,
) -> str:
    """The ``userId`` a service-account agent's knowledge is searched and read as.

    Its bound service account when it names one, whose reach is what an
    administrator shared with it; otherwise its creator. Only knowledge: the
    run itself (skills, run ownership, artifacts, audit) stays the person
    asking, and the agent's actions use the connections stored on the agent.

    Checked on every run, since an account can be moved, removed or switched
    off after it was bound or after the agent was made: the identity must be a
    live account of the caller's org, and a binding must still be a service
    account. A binding that stopped working is refused rather than replaced by
    the creator, which would widen the agent's reach.
    """
    binding_user_id = agent.get("serviceAccountUserId")
    bound = bool(binding_user_id)
    identity_key = binding_user_id or agent.get("createdBy")

    # Switched off when it passed to an heir with its deleted creator's work: it would otherwise run with the
    # heir's reach without the heir having chosen that.
    if not bound and agent.get("isActive") is False:
        raise HTTPException(
            status_code=409,
            detail="This agent is switched off. Its owner can turn it back on.",
        )

    if not identity_key:
        logger.error("Agent %s has no createdBy, so its knowledge permissions cannot be resolved", agent.get("_key"))
        raise HTTPException(status_code=500, detail=action_failed("run this agent"))
    # A binding stores the account's `userId`; `createdBy` stores the user node's own key.
    identity_doc = (
        # Scoped to the caller's org: a `userId` can have a row in more than one org.
        await graph_provider.get_user_by_user_id(str(identity_key), raise_on_error=True, org_id=caller_org_id)
        if bound
        else await graph_provider.get_document(
            str(identity_key), CollectionNames.USERS.value, raise_on_error=True,
        )
    )
    if not identity_doc:
        logger.warning("Agent %s: its %s %s is not found", agent.get("_key"), "binding" if bound else "creator", identity_key)
        raise HTTPException(status_code=403, detail=_AGENT_IDENTITY_GONE["deleted" if bound else "creator"])
    identity_org = str(identity_doc.get("orgId") or "").strip()
    caller_org = str(caller_org_id or "").strip()
    # Empty or mismatched org must never let a caller read as another org's identity.
    if not identity_org or not caller_org or identity_org != caller_org:
        raise AgentNotFoundError(str(agent.get("_key") or identity_key))
    if bound and identity_doc.get("kind") != "service":
        logger.warning("Agent %s is bound to %s, which is no longer a service account", agent.get("_key"), identity_key)
        raise HTTPException(status_code=403, detail=_AGENT_IDENTITY_GONE["not service"])
    if not _is_live_identity(identity_doc):
        # Deleted wins when both are set: soft-delete clears `isActive` and leaves `isDisabled` as it was.
        switched_off = identity_doc.get("isDisabled") is True and identity_doc.get("isActive") is not False
        # The caller is told (403) and only the agent's owner can fix it: not an alert.
        logger.warning(
            "Agent %s: its %s %s has been %s", agent.get("_key"), "binding" if bound else "creator",
            identity_key, "switched off" if switched_off else "deleted",
        )
        key = ("switched off" if switched_off else "deleted") if bound else "creator"
        raise HTTPException(status_code=403, detail=_AGENT_IDENTITY_GONE[key])
    identity_user_id = identity_doc.get("userId")
    if not identity_user_id:
        logger.error("Agent %s: its identity %s has no userId", agent.get("_key"), identity_key)
        raise HTTPException(status_code=500, detail=action_failed("run this agent"))
    return str(identity_user_id)


async def _assert_agent_belongs_to_caller_org(
    agent: dict[str, Any],
    graph_provider: IGraphDBProvider,
    caller_org_id: str,
    agent_id: str,
) -> None:
    """404 unless the agent belongs to the caller's org. Used before any
    exists-vs-type distinction so other orgs cannot probe agent keys.

    The org is the one the agent document names, else its creator's. A creator
    who was removed or switched off still names their org, so that is no reason
    to refuse; only an agent that cannot be placed in an org is refused.

    TODO: persist orgId on the agent instance and backfill existing docs. The
    creator's org is the only proxy for older agents, and costs a USERS lookup.
    """
    caller_org = str(caller_org_id or "").strip()
    agent_org = str(agent.get("orgId") or "").strip()
    if not agent_org:
        creator_key = agent.get("createdBy")
        if not creator_key or not caller_org:
            raise AgentNotFoundError(agent_id)
        creator_doc = await await_or_503(graph_provider.get_document(str(creator_key), CollectionNames.USERS.value, raise_on_error=True))
        agent_org = str((creator_doc or {}).get("orgId") or "").strip()
    if not agent_org or not caller_org or agent_org != caller_org:
        raise AgentNotFoundError(agent_id)


def _agent_service(
    services: dict[str, Any], request: Request | None = None, *, hooks: AgentWriteHooks | None = None,
) -> AgentService:
    """`request` lets the caller bind a service account, once its live role says it administers
    the org; without it no binding can change. `hooks`: what a save of this API checks and adds."""
    return get_chat_extension().agent_service_class()(
        graph=services["graph_provider"],
        config=services.get("config_service"),
        logger=services["logger"],
        admin_check=(
            None if request is None
            # Built lazily: the gate runs only when a binding is actually being set.
            else lambda **kwargs: _only_an_administrator_may_bind(request, services["config_service"], **kwargs)
        ),
        hooks=hooks,
        bind_log_fields=None if request is None else lambda **fields: bind_request_log_fields(request, **fields),
        add_log_fields=None if request is None else lambda **fields: add_request_log_fields(request, **fields),
    )


async def _build_agent_actor(
    user_context: dict[str, Any], services: dict[str, Any], *, is_admin: bool = False,
) -> AgentActor:
    user_doc = await _get_user_document(user_context["userId"], services["graph_provider"], services["logger"])
    return AgentActor(
        user_key=user_doc["_key"],
        user_id=user_context["userId"],
        org_id=user_context["orgId"],
        is_admin=is_admin,
    )


# The fields of an agent edit that change what it can act on.
_TOOL_FIELDS = ("toolsets", "mcpServers", "apiToolsetTools")


async def _administers_for_a_tool_edit(request: Request, services: dict[str, Any], patch: AgentPatch) -> bool:
    """Whether the caller administers the org, asked only of an edit that names an agent's tools in a
    build where only an admin changes a service agent's: the live role Node reports, never a flag on the
    request. A role that can't be confirmed counts as not an admin, so such an edit is refused."""
    if not agent_credentials_admin_only() or not any(f in patch.to_update_body() for f in _TOOL_FIELDS):
        return False
    try:
        role = await fetch_caller_role(request, services.get("config_service"))
    except Exception as e:
        _log.warning("agent.update: the caller's role could not be read: %s", type(e).__name__)
        return False
    return role.status is CallerRoleStatus.VALID and role.is_admin


async def _agent_engine_settings(
    request: Request,
    services: dict[str, Any],
    org_key: str,
    agent_key: str,
    body: dict[str, Any],
    stored: dict[str, Any] | None,
) -> AgentEngineSettings | None:
    """The engine settings this write stores, checked under the org's engine ceiling (AG1); only an org
    admin turns an agent into an engine agent (P2.11e). The ceiling is the engine-profile document's while it is
    the record, else the org's live layer, which this process shares with its inline claimer."""
    from app.api.routes.harness import inline_claimer

    try:
        return await agent_engine_settings(
            org_key,
            agent_key,
            body,
            stored,
            lambda: engine_profiles(services["config_service"], lambda: inline_claimer(request).live_layer()),
            caller_is_admin=is_request_admin(request),
        )
    except EngineSettingsRefused as refused:
        raise AgentError(detail=f"{refused} [{refused.code}]", status_code=refused.status) from None


async def _agent_role_models(
    services: dict[str, Any], agent_key: str, body: dict[str, Any]
) -> dict[str, RoleModel] | None:
    """The role models this write stores (MA1), each a configured LLM; ``None``: the write does not name them."""
    try:
        return await agent_role_models(
            agent_key, body, lambda: configured_llm_entries(services["config_service"], fresh=True)
        )
    except RoleModelsRefused as refused:
        raise AgentError(detail=f"Invalid request: {refused} [{refused.code}]", status_code=400) from None


def _agent_gates(body: dict[str, Any]) -> dict[str, Any] | None:
    """The run gates this write stores (WP-31 D); ``None``: the write does not name them; ``{}``: it clears them."""
    try:
        return agent_gates(body)
    except AgentGatesRefused as refused:
        raise AgentError(detail=f"Invalid request: {refused} [{refused.code}]", status_code=400) from None


def _agent_environment(body: dict[str, Any]) -> dict[str, Any] | None:
    """The environment this write stores (C20.18); ``None``: the write does not name it; ``{}``: it clears it."""
    try:
        return agent_environment(body)
    except AgentEnvironmentRefused as refused:
        raise AgentError(detail=f"Invalid request: {refused} [{refused.code}]", status_code=400) from None


def _is_web_search_enabled(selected_tools: list[str] | None, *, is_universal_agent: bool = False) -> bool:
    """Whether web_search should remain enabled for this request.

    `selected_tools is None` means "all actions", so web_search stays enabled.
    When an explicit tools list is provided, require a web_search entry.

    The universal agent's tool pickers (composer and project) never list web search; its
    Web Search switch (`agentCapabilities.webSearch`) is the control. A narrowed or
    project-scoped tool list there must not switch web search off behind that switch.
    """
    if selected_tools is None or is_universal_agent:
        return True

    for tool in selected_tools:
        tool_name = str(tool).strip().lower()
        if tool_name == "web_search" or tool_name.startswith("web_search."):
            return True
    return False


def _project_sources(allowed_filters: dict[str, Any] | None) -> dict[str, list[str]] | None:
    """The project's sources, which Node sends with a turn that selects below
    app level; None for a turn outside a project."""
    if not isinstance(allowed_filters, dict):
        return None
    return {
        key: [i for i in allowed_filters.get(key) or [] if isinstance(i, str)]
        if isinstance(allowed_filters.get(key), list) else []
        for key in ("apps", "recordGroups", "records")
    }


async def _resolve_turn_filters(
    *,
    agent_id: str,
    agent_knowledge: list[dict[str, Any]],
    requested_filters: dict[str, Any] | None,
    graph_provider: IGraphDBProvider,
    caller_user_id: str,
    org_id: str,
    logger: Logger,
    project_sources: dict[str, list[str]] | None = None,
    connection_sources: dict[str, list[str]] | None = None,
    retrieval_user_id: str | None = None,
    searches_knowledge: bool = True,
    admit_project_collections: bool = True,
    strict: bool = False,
) -> dict[str, Any]:
    """This turn's source filters, never wider than the agent's knowledge.

    Ids outside it are dropped, except the caller's own project collection
    (see ``admit_caller_project_collections``) when ``admit_project_collections``:
    an unbound service-account agent searches no collection. A selection below app level
    is resolved once here, as the identity the search runs as, and bounded by
    a saved agent's sources and by the project's.

    Raises:
        SelectionTooLargeError, SelectionNotReadyError: the selection cannot
            be searched as asked.
    """
    is_universal_agent = agent_id == "agentIdPlaceholder"
    # The chat extension reads the request's own filters first (a value there may not be a record selection), so the agent's sources
    # are resolved from the filters the user really chose.
    # Under strict scope an empty list means no source. A hook that dropped one would leave a missing bucket, which the
    # agent's sources fill, so the project's chat would search everything. Read before the hook, which may edit in place.
    sent_empty = [key for key in ("apps", "kb") if strict and (requested_filters or {}).get(key) == []]
    resolved_request = await get_chat_extension().prepare_requested_filters(
        requested_filters, agent_id=agent_id, org_id=org_id, caller_user_id=caller_user_id, graph_provider=graph_provider, logger=logger,
    )
    if sent_empty:
        # A hook that returns None leaves the request as it edited it.
        base = resolved_request if resolved_request is not None else (requested_filters or {})
        resolved_request = {**base, **{key: [] for key in sent_empty if base.get(key) is None}}
    scope = resolve_agent_filters(
        agent_knowledge,
        dict(resolved_request) if resolved_request is not None else requested_filters,
        is_universal_agent=is_universal_agent,
    )
    filters = scope.filters
    dropped_kbs = list(scope.dropped_kb_ids)
    if dropped_kbs and admit_project_collections:
        admitted = await admit_caller_project_collections(
            graph_provider,
            kb_ids=dropped_kbs,
            caller_user_id=caller_user_id,
            org_id=org_id,
            logger=logger,
        )
        filters["kb"] = [*filters["kb"], *admitted]
        dropped_kbs = [k for k in dropped_kbs if k not in admitted]
    if scope.unreadable_source_ids:
        logger.warning(
            "Knowledge sources of agent %s (org %s) have a stored limit that cannot be read "
            "and are not searched: %s",
            agent_id, org_id, list(scope.unreadable_source_ids),
        )
    # Info, not warning: a project chat on a saved agent routinely sends the
    # project's other sources, so a drop is normal traffic, not an attack signal.
    if scope.dropped_app_ids or dropped_kbs:
        logger.info(
            "Dropped sources outside the agent's knowledge: agent=%s org=%s caller=%s "
            "apps=%s kb=%s",
            agent_id, org_id, caller_user_id, list(scope.dropped_app_ids), dropped_kbs,
        )
    if strict:
        # Before the connected app's limit is applied: a project left with no source then reaches nothing, and the
        # limit only bounds the pick, never stands in for it (``within_connection``).
        filters[STRICT_SCOPE_FILTER_KEY] = True
    # A turn with internal search switched off never uses the selection, so
    # one that cannot be searched must not fail it. A saved agent is bound to
    # its sources even without a selection, and a connected app to its limit.
    if searches_knowledge and (
        has_selection(filters) or connection_sources is not None or not is_universal_agent
    ):
        agent_sources = None
        if not is_universal_agent:
            # The caller's project collection was admitted above.
            agent_sources = {**scope.sources, "apps": [*scope.sources["apps"], *filters["kb"]]}
        filters = await prepare_turn_scope(
            graph_provider, retrieval_user_id or caller_user_id, org_id, filters,
            agent_sources=agent_sources, project_sources=project_sources,
            connection_sources=connection_sources,
        )
    elif connection_sources is not None:
        filters = within_connection(filters, connection_sources)
    # A copy taken before the hook: one that changes `filters` in place must not move the bounds it is checked against.
    held = copy.deepcopy({k: filters[k] for k in _HELD_BOUNDS if k in filters})
    prepared = await get_chat_extension().prepare_filters(
        filters, requested_filters=requested_filters, agent_id=agent_id, org_id=org_id,
        caller_user_id=caller_user_id, graph_provider=graph_provider, logger=logger,
    )
    return _keep_bounds(held, prepared)


#: The bounds this turn was given: the hook may narrow them, never widen, drop or replace one.
_HELD_BOUNDS = (*AGENT_BOUND_FILTER_KEYS, *PROJECT_BOUND_FILTER_KEYS, *CONNECTION_BOUND_FILTER_KEYS)


def _keep_bounds(bounded: dict[str, Any], prepared: dict[str, Any]) -> dict[str, Any]:
    """``prepared`` with each bound of ``bounded`` kept: a bound may lose ids, but an id it did not hold, or a missing or
    reshaped bound, is replaced by the bound as it was."""
    out = dict(prepared)
    for key in _HELD_BOUNDS:
        if key not in bounded:
            continue
        held, given = bounded[key], out.get(key)
        if isinstance(held, list) and isinstance(given, list):
            kept = set(held)
            out[key] = [v for v in given if v in kept]
        else:
            out[key] = held
    return out


async def _licensed_for_a_run(config_service: ConfigurationService, logger: Logger) -> bool:
    """`permission_sync_licensed` for a run. A licence that cannot be read counts as none: the turn
    goes on with the sources everyone can see, instead of failing or of reading as its creator."""
    try:
        return await permission_sync_licensed(config_service)
    except Exception:
        logger.warning("The licence could not be read; an unbound service-account agent searches open sources only",
                       exc_info=True)
        return False


async def _knowledge_within_connection(
    graph_provider: IGraphDBProvider,
    user_id: str,
    org_id: str,
    agent_knowledge: list[dict[str, Any]],
    connection_sources: dict[str, list[str]] | None,
) -> list[dict[str, Any]]:
    """``agent_knowledge`` as a connected app limited to ``connection_sources``
    may see it: a source the limit names whole as it is, one it reaches only
    through some of its folders or files marked as partly shared, and every
    other source left out. Unchanged without a limit.

    Raises:
        SelectionTooLargeError, PermissionVerificationUnavailableError: see
            ``resolve_selection_scope``.
    """
    if connection_sources is None:
        return agent_knowledge
    whole, partial = await connection_coverage(graph_provider, user_id, org_id, connection_sources)
    kept: list[dict[str, Any]] = []
    for k in agent_knowledge:
        connector_id = k.get("connectorId") if isinstance(k, dict) else None
        if connector_id in whole:
            kept.append(k)
        elif connector_id in partial:
            kept.append({**k, PARTLY_SHARED_KEY: True})
    return kept


def _filter_knowledge_by_enabled_sources(
    agent_knowledge: list[dict[str, Any]],
    filters: dict[str, Any],
) -> list[dict[str, Any]]:
    """
    Filter agent_knowledge to only include entries enabled via filters.

    KB collections and app connectors are both UUID-identified connectors
    now, but the two enabled-sets are still tracked in separate filter
    buckets upstream — a KB entry's connectorId is only ever placed in
    filters["kb"], NEVER filters["apps"] (see the `!= "KB"` exclusion a
    few lines above each call site). So each entry must be checked
    against the bucket matching ITS OWN type, not filters["apps"] alone —
    checking only "apps" silently dropped every KB entry whenever at
    least one app connector was also configured.

    When the caller explicitly supplies filter keys (even as empty lists),
    empty means "nothing enabled" — return []. Pass-through (return the
    full list unfiltered) only happens when NEITHER key is present at all.
    """
    apps_present = "apps" in filters
    kb_present = "kb" in filters

    if not apps_present and not kb_present:
        return agent_knowledge

    # A selection below app level keeps the sources it touches enabled: the
    # tools that work per app (the source catalog, browsing) read this list.
    touched = set(filters.get(SELECTION_APPS_FILTER_KEY) or [])
    enabled_apps = set(filters.get("apps") or []) | touched
    enabled_kb = {
        cid for cid in (filters.get("kb") or [])
        if cid and cid != NO_KB_SELECTED_FILTER
    } | touched

    result: list[dict[str, Any]] = []
    for k in agent_knowledge:
        if not isinstance(k, dict):
            continue
        is_kb = (k.get("type") or "").strip().upper() == "KB"
        enabled_set = enabled_kb if is_kb else enabled_apps
        if k.get("connectorId", "") in enabled_set:
            result.append(k)
    return result


async def _refuse_unapproved_mcp_tools(services: dict[str, Any], mcp_servers_with_tools: dict[str, dict[str, Any]]) -> None:
    """With `MCP_HUB` on, an agent is saved only with the MCP tools the build's admission policy lets it attach
    (D-MCP-5; with no admin approval of MCP tools, every tool): a run pinned on a tool the policy holds could never
    be built, so the attachment is refused here, naming the tools, instead of at the first chat."""
    from app.harness.mcp_hub.settings import hub_enabled
    from app.harness.mcp_hub.tool_admission import mcp_tool_admission
    from harness_core.mcp_hub.errors import ManifestUnavailable, ToolUnapproved

    if not mcp_servers_with_tools or not hub_enabled():
        return
    config_service = services["config_service"]
    admission = mcp_tool_admission()
    if not await admission.requires_admin_approval(bound_org_id() or "", config_service):
        return
    refused: dict[str, list[str]] = {}
    try:
        for instance_id, server in mcp_servers_with_tools.items():
            unapproved = await admission.unapproved(config_service, instance_id, [t["name"] for t in server["tools"]])
            if unapproved:
                refused[instance_id] = unapproved
    except ManifestUnavailable as e:
        raise HTTPException(
            status_code=HttpStatusCode.SERVICE_UNAVAILABLE.value,
            detail={"reasonCode": e.reason_code, "message": "The approved MCP tools could not be read. Try again in a moment."},
        ) from e
    if refused:
        named = "; ".join(
            f"{mcp_servers_with_tools[i]['displayName']}: {', '.join(tools)}" for i, tools in sorted(refused.items())
        )
        raise HTTPException(
            status_code=HttpStatusCode.BAD_REQUEST.value,
            detail={
                "reasonCode": ToolUnapproved.reason_code,
                "message": f"These MCP tools are not approved yet and cannot be attached: {named}.",
                "tools": refused,
            },
        )


# What an agent shows of a skill on it that the caller cannot see: which skill it runs, and
# whether that skill still works (the builder warns on a disabled or replaced one). The skill's
# content, resources, usage and the rest of its metadata stay with its owner.
_SKILL_FIELDS_SHOWN_WITH_AN_AGENT = ("name", "description", "status", "replacedBy")


async def _skills_as_the_caller_may_see_them(
    skills: list[dict[str, Any]],
    user_key: str,
    graph_provider: IGraphDBProvider,
) -> list[dict[str, Any]]:
    """The agent's skill entries, each skill the caller cannot see (the skill store's read in
    the bound org, scoped to the caller, or no longer readable) cut to
    `_SKILL_FIELDS_SHOWN_WITH_AN_AGENT`."""
    if not skills:
        return []
    org_id = current_org_id()
    try:
        teams = [str(r["teamId"]) for r in await graph_provider.get_user_team_roles(user_key, org_id) or []]
    except Exception:
        teams = []  # an unreadable membership shows no team's skill
    from app.edition_services import skill_store

    store = skill_store(graph_provider, org_id, user_key, visibility=SkillVisibility.of([user_key], teams=teams))
    shown: list[dict[str, Any]] = []
    for skill in skills:
        name = skill.get("name")
        if name and await store.exists(name):
            shown.append(skill)
        else:
            shown.append({field: skill.get(field) for field in _SKILL_FIELDS_SHOWN_WITH_AN_AGENT})
    return shown


def _stored_default_effort(llm_config: dict[str, Any], model_key: str, logger: Logger) -> dict[str, str]:
    try:
        custom = model_custom_reasoning_effort(llm_config)
        effort = custom or model_default_reasoning_effort(llm_config)
    except ValueError as e:
        log_event(logger, "agent.model.default_effort_ignored", model_key=model_key, error_type=type(e).__name__)
        return {}
    return {"customReasoningEffort" if custom else "defaultReasoningEffort": effort} if effort else {}


async def _enrich_agent_models(agent: dict[str, Any], config_service: ConfigurationService, logger: Logger) -> None:
    """Enrich agent models with full configurations from etcd.

    Agents may be created/updated with no models, in which case they fall
    back to the organization's default LLM at chat time (see
    `get_llm_for_chat`). `usesOrgDefault` surfaces that state to API
    consumers without persisting it as a separate field on the agent doc.
    """
    model_entries = agent.get("models", [])

    if not model_entries or not isinstance(model_entries, list):
        agent["models"] = []
        agent["usesOrgDefault"] = True
        return

    agent["usesOrgDefault"] = False

    try:
        ai_models = await config_service.get_config(config_node_constants.AI_MODELS.value, use_cache=False)
        llm_configs = ai_models.get("llm", []) if ai_models else []

        enriched_models = []
        for model_entry in model_entries:
            # Parse "modelKey_modelName" format
            if isinstance(model_entry, str) and "_" in model_entry:
                parts = model_entry.split("_", 1)
                model_key = parts[0]
                model_name = parts[1] if len(parts) > 1 else model_key
            else:
                model_key = model_entry
                model_name = None

            # Find matching config
            matching_config = next(
                (cfg for cfg in llm_configs if cfg.get("modelKey") == model_key),
                None
            )

            if matching_config:
                if not model_name:
                    config_data = matching_config.get("configuration", {})
                    raw_model_name = config_data.get("model", matching_config.get("modelName", model_key))
                    # Handle comma-separated model names
                    if isinstance(raw_model_name, str) and "," in raw_model_name:
                        model_name = raw_model_name.split(",")[0].strip()
                    else:
                        model_name = raw_model_name

                enriched_models.append({
                    "modelKey": model_key,
                    "modelName": model_name,
                    "provider": matching_config.get("provider", ""),
                    "isReasoning": matching_config.get("isReasoning", False),
                    "isMultimodal": matching_config.get("isMultimodal", False),
                    "isDefault": matching_config.get("isDefault", False),
                    "modelType": "llm",
                    "modelFriendlyName": model_display_name(matching_config, model_name),
                    **_stored_default_effort(matching_config, model_key, logger),
                })
            else:
                log_event(logger, "agent.model.unknown", level=logging.DEBUG, model_key=model_key)
                enriched_models.append({
                    "modelKey": model_key,
                    "modelName": model_name or model_key,
                    "provider": "unknown",
                    "isReasoning": False,
                    "isMultimodal": False,
                    "isDefault": False,
                    "modelType": "llm",
                    "modelFriendlyName": model_display_name(None, model_name),
                })

        agent["models"] = enriched_models
    except SecretUnavailable:
        raise
    except Exception as e:
        error_class.log_failure(logger, "agent.route.failed", e, op="enrich_models", include_error_text=False)
# The base implementations, under names nothing rebinds. An edition may replace
# get_services, _enrich_agent_models and sa_forces_org_sharing when it loads
# (handlers look them up as module globals at call time); tests of the base
# behaviour pin these back.
_base_get_services = get_services
_base_enrich_agent_models = _enrich_agent_models
_base_sa_forces_org_sharing = sa_forces_org_sharing


def _parse_request_body(body: bytes) -> dict[str, Any]:
    """Parse and validate JSON request body"""
    if not body:
        raise InvalidRequestError("Request body is required")

    try:
        parsed = json.loads(body.decode('utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise InvalidRequestError(
            "Invalid JSON. Check that the request body is valid JSON and try again."
        ) from e
    if not isinstance(parsed, dict):
        raise InvalidRequestError("The request body must be a JSON object, such as {\"name\": \"My agent\"}.")
    return parsed


def _mark_deprecated_tools(agent: dict[str, Any], logger: Logger) -> None:
    """
    Annotate agent.toolsets[].tools[] with deprecated=True when the tool's
    fullName is no longer present in the in-memory tool registry
    (i.e. its @tool was removed from code since the agent was created/edited).
    Mutates `agent` in place.

    NOTE: The old global tools registry has been removed. This function is
    currently a no-op until a replacement registry is wired in.
    """
    return


async def agent_for_chat(
    agent: dict[str, Any],
    graph_provider: IGraphDBProvider,
    org_key: str,
    agent_id: str,
    config_service: ConfigurationService | None,
    *,
    resolved: bool = False,
    skills: bool = True,
) -> dict[str, Any]:
    """The definition an agent chat runs: the latest published version (OWD-14), not an unpublished draft. Where the
    agent harness is off for the org it is the saved agent, as a release without versions ran (ADR-OPS-08). Node
    resolves a turn (``X-PipesHub-Resolved``) only for an org with the harness on, so a resolved turn reads no
    setting for it. ``skills=False`` is for a caller that reads no skill of it: they stay as the version froze them,
    unchecked."""
    if not resolved and not await is_agent_harness_on(config_service):
        return agent
    version = await AgentVersionStore(graph_provider).current(org_key, agent_id, agent)
    published = pinned_agent(agent, version)
    return await without_replaced_skills(graph_provider, org_key, published, version) if skills else published


def _assigned_skill_names(agent: dict[str, Any]) -> list[str] | None:
    """The skills a chat of ``agent`` is limited to; None: it assigns none. One whose skills were all replaced since
    its version was published still has an assignment, of none."""
    names = [s["name"] for s in agent.get("skills", []) if isinstance(s, dict) and s.get("name")]
    return names or ([] if agent.get(REPLACED_SKILLS_FIELD) else None)


# ============================================================================
# Agent Template Endpoints
# ============================================================================

@router.post("/template/create", dependencies=[Depends(require_scopes(OAuthScopes.AGENT_WRITE))])
async def create_agent_template(request: Request) -> JSONResponse:
    """Create a new agent template"""
    try:
        services = await get_services(request)
        user_context = _get_user_context(request)

        body = _parse_request_body(await request.body())
        _validate_required_fields(body, ["name", "description", "systemPrompt"], ("startMessage",))

        user_doc = await _get_user_document(user_context["userId"], services["graph_provider"], services["logger"], org_id=bound_org_id())
        time = get_epoch_timestamp_in_ms()
        template_key = str(uuid.uuid4())
        bind_request_log_fields(request, template_id=template_key)

        template = {
            "_key": template_key,
            "name": body["name"].strip(),
            "description": body["description"].strip(),
            "startMessage": (body.get("startMessage") or "").strip() or "Hello! How can I help you today?",
            "systemPrompt": body["systemPrompt"].strip(),
            "tools": body.get("tools", []),
            "models": body.get("models", []),
            "memory": body["memory"] if body.get("memory") is not None else {"type": []},
            "tags": body.get("tags", []),
            "orgId": user_context["orgId"],
            "isActive": True,
            "createdBy": user_doc["_key"],
            "createdAtTimestamp": time,
            "updatedAtTimestamp": time,
            "isDeleted": body.get("isDeleted", False),
        }

        user_template_access = {
            "_from": f"{CollectionNames.USERS.value}/{user_doc['_key']}",
            "_to": f"{CollectionNames.AGENT_TEMPLATES.value}/{template_key}",
            "role": "OWNER",
            "type": "USER",
            "createdAtTimestamp": time,
            "updatedAtTimestamp": time,
        }

        try:
            result = await services["graph_provider"].batch_upsert_nodes([template], CollectionNames.AGENT_TEMPLATES.value)
        except SchemaValidationError as e:
            # The body carried a value the template schema refuses: the caller's mistake, and retrying cannot help.
            # Only the field path goes back; the collection and schema detail stay out of the answer.
            platform_events.emit("graph.write.rejected", collection=e.collection)
            err = e.original_error
            path = ".".join(str(p) for p in err.path) if err is not None and getattr(err, "path", None) else ""
            rejected = HTTPException(status_code=400, detail=f"Invalid agent template: {path}" if path else "Invalid agent template")
            mark_request_failure(request, rejected, reason="schema_rejected")
            raise rejected from e
        if not result:
            raise HTTPException(status_code=500, detail="Failed to create agent template")

        result = await services["graph_provider"].batch_create_edges([user_template_access], CollectionNames.PERMISSION.value)
        if not result:
            raise HTTPException(status_code=500, detail="Failed to create template access")

        return JSONResponse(
            status_code=200,
            content={
                "status": "success",
                "message": "Agent template created successfully",
                "template": template,
            }
        )
    except HTTPException:
        raise
    except Exception as e:
        raise _route_failure(request, e, "create this template", writes_body=True) from e


@router.get("/template/list", dependencies=[Depends(require_scopes(OAuthScopes.AGENT_READ))])
async def get_agent_templates(request: Request) -> JSONResponse:
    """Get all agent templates"""
    try:
        services = await get_services(request)
        user_context = _get_user_context(request)

        user_doc = await _get_user_document(user_context["userId"], services["graph_provider"], services["logger"], org_id=bound_org_id())
        templates = await await_or_503(services["graph_provider"].get_all_agent_templates(user_doc["_key"], raise_on_error=True))

        return JSONResponse(
            status_code=200,
            content={
                "status": "success",
                "message": "Agent templates retrieved successfully",
                "templates": templates or [],
            }
        )
    except HTTPException:
        raise
    except Exception as e:
        raise _route_failure(request, e, "load agent templates") from e


@router.get("/template/{template_id}", dependencies=[_TEMPLATE_ID_LOG, Depends(require_scopes(OAuthScopes.AGENT_READ))])
async def get_agent_template(request: Request, template_id: str) -> JSONResponse:
    """Get an agent template by ID"""
    try:
        services = await get_services(request)
        user_context = _get_user_context(request)

        user_doc = await _get_user_document(user_context["userId"], services["graph_provider"], services["logger"], org_id=bound_org_id())
        template = await get_template_or_503(services["graph_provider"], template_id, user_doc["_key"])

        if not template:
            raise AgentTemplateNotFoundError(template_id)

        return JSONResponse(
            status_code=200,
            content={
                "status": "success",
                "message": "Agent template retrieved successfully",
                "template": template,
            }
        )
    except HTTPException:
        raise
    except Exception as e:
        raise _route_failure(request, e, "load this template") from e


@router.post("/template/{template_id}/clone", dependencies=[_TEMPLATE_ID_LOG, Depends(require_scopes(OAuthScopes.AGENT_WRITE))])
async def clone_agent_template(request: Request, template_id: str) -> JSONResponse:
    """Clone an agent template"""
    try:
        services = await get_services(request)
        user_context = _get_user_context(request)
        graph_provider = services["graph_provider"]
        user_doc = await _get_user_document(user_context["userId"], graph_provider, services["logger"], org_id=bound_org_id())

        # The provider copies any template by key, so the caller's access is checked here.
        if not await get_template_or_503(graph_provider, template_id, user_doc["_key"]):
            raise AgentTemplateNotFoundError(template_id)

        # A copy whose owner edge fails must not be left behind, unreachable by anyone.
        cloned_template_id = None
        transaction_id = await graph_provider.begin_transaction(
            read=[CollectionNames.AGENT_TEMPLATES.value],
            write=[CollectionNames.AGENT_TEMPLATES.value, CollectionNames.PERMISSION.value, *LOCK_COLLECTIONS],
        )
        try:
            cloned_template_id = await graph_provider.clone_agent_template(template_id, transaction=transaction_id)
            if not cloned_template_id:
                raise HTTPException(status_code=500, detail="Failed to clone agent template")

            time = get_epoch_timestamp_in_ms()
            owner_access = {
                "_from": f"{CollectionNames.USERS.value}/{user_doc['_key']}",
                "_to": f"{CollectionNames.AGENT_TEMPLATES.value}/{cloned_template_id}",
                "role": "OWNER",
                "type": "USER",
                "createdAtTimestamp": time,
                "updatedAtTimestamp": time,
            }
            if not await graph_provider.batch_create_edges(
                [owner_access], CollectionNames.PERMISSION.value, transaction=transaction_id
            ):
                raise HTTPException(status_code=500, detail="Failed to create template access")
            await graph_provider.commit_transaction(transaction_id)
        except Exception:
            try:
                await graph_provider.rollback_transaction(transaction_id)
            except Exception as rollback_error:
                _rollback_failed(_log, rollback_error)
            # Neo4j without explicit transactions commits each write, so rollback may leave it.
            if cloned_template_id:
                try:
                    if await graph_provider.get_document(cloned_template_id, CollectionNames.AGENT_TEMPLATES.value):
                        await graph_provider.delete_nodes([cloned_template_id], CollectionNames.AGENT_TEMPLATES.value)
                except Exception as cleanup_error:
                    _cleanup_failed(_log, cleanup_error, template_id=cloned_template_id)
            raise

        return JSONResponse(
            status_code=200,
            content={
                "status": "success",
                "message": "Agent template cloned successfully",
                "templateId": cloned_template_id,
            }
        )
    except HTTPException:
        raise
    except Exception as e:
        raise _route_failure(request, e, "copy this template") from e


@router.delete("/template/{template_id}", dependencies=[_TEMPLATE_ID_LOG, Depends(require_scopes(OAuthScopes.AGENT_WRITE))])
async def delete_agent_template(request: Request, template_id: str) -> JSONResponse:
    """Delete an agent template"""
    try:
        services = await get_services(request)
        user_context = _get_user_context(request)

        user_doc = await _get_user_document(user_context["userId"], services["graph_provider"], services["logger"], org_id=bound_org_id())
        template = await get_template_or_503(services["graph_provider"], template_id, user_doc["_key"])
        if not template:
            raise AgentTemplateNotFoundError(template_id)
        if not template.get("can_delete", False):
            raise PermissionDeniedError("delete this template (only owner can delete)")

        result = await services["graph_provider"].delete_agent_template(template_id, user_doc["_key"])

        if not result:
            raise HTTPException(status_code=500, detail="Failed to delete agent template")

        return JSONResponse(
            status_code=200,
            content={"status": "success", "message": "Agent template deleted successfully"}
        )
    except HTTPException:
        raise
    except Exception as e:
        raise _route_failure(request, e, "delete this template") from e


@router.put("/template/{template_id}", dependencies=[_TEMPLATE_ID_LOG, Depends(require_scopes(OAuthScopes.AGENT_WRITE))])
async def update_agent_template(request: Request, template_id: str) -> JSONResponse:
    """Update an agent template"""
    try:
        services = await get_services(request)
        user_context = _get_user_context(request)

        body = _parse_request_body(await request.body())
        user_doc = await _get_user_document(user_context["userId"], services["graph_provider"], services["logger"], org_id=bound_org_id())
        if "memory" in body and body["memory"] is None:
            body["memory"] = {"type": []}

        template = await get_template_or_503(services["graph_provider"], template_id, user_doc["_key"])
        if not template:
            raise AgentTemplateNotFoundError(template_id)
        if not template.get("can_edit", False):
            raise PermissionDeniedError("edit this template (only owner can edit)")

        result = await services["graph_provider"].update_agent_template(template_id, body, user_doc["_key"])
        if not result:
            raise HTTPException(status_code=500, detail="Failed to update agent template")

        return JSONResponse(
            status_code=200,
            content={"status": "success", "message": "Agent template updated successfully"}
        )
    except HTTPException:
        raise
    except Exception as e:
        raise _route_failure(request, e, "save this template", writes_body=True) from e


# ============================================================================
# Agent CRUD Endpoints
# ============================================================================

async def _create_content(
    request: Request,
    *,
    origin: AgentOrigin,
    provenance: ChatProvenance | None = None,
    planned: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Creates the agent ``planned`` describes, else the request's body, through the agent service, and makes it
    its first version. Answers the create route's response."""
    try:
        services = await get_services(request)
        user_context = _get_user_context(request)

        body = planned if planned is not None else _parse_request_body(await request.body())
        _validate_required_fields(body, ["name"], ("description", "startMessage", "systemPrompt", "instructions"))

        actor = await _build_agent_actor(user_context, services)
        agent_service = _agent_service(
            services, request, hooks=_write_hooks(request, services, body, actor.user_key),
        )
        try:
            spec = agent_service.spec_model.model_validate(body)
        except ValidationError as e:
            raise HTTPException(status_code=400, detail=action_failed("create this agent")) from e

        created = await agent_service.create(actor, spec, origin=origin, provenance=provenance)
        bind_request_log_fields(request, agent_id=created.agent_key)
        org_key = actor.org_id
        graph_provider = services["graph_provider"]
        await _sync_agent(services, org_key, created.agent_key)
        try:
            created_agent = await graph_provider.get_agent(created.agent_key, org_key)
            if created_agent:
                await AgentVersionStore(graph_provider).publish(
                    org_key, created.agent_key, created_agent, published_by=user_context["userId"],
                )
        except Exception as e:
            # Its first run or read makes version 1 instead (AgentVersionStore.current).
            error_class.log_failure(services["logger"], "agent.route.failed", e, op="first_version", include_error_text=False)

        response_agent = created.agent
        decode_agent_json_fields(response_agent)
        status = "partial_success" if created.warnings else "success"
        message = (
            f"Agent created with warnings: {len(created.warnings)} attachment(s) failed"
            if created.warnings else "Agent created successfully"
        )
        return {
            "status": status,
            "message": message,
            "agent": response_agent,
            "warnings": created.warnings or None,
        }

    except HTTPException:
        raise
    except Exception as e:
        raise _route_failure(request, e, "create this agent", writes_body=True) from e


async def _create_from_body(
    request: Request,
    *,
    origin: AgentOrigin,
    provenance: ChatProvenance | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=200, content=await _create_content(request, origin=origin, provenance=provenance),
    )


def _write_hooks(
    request: Request, services: dict[str, Any], body: dict[str, Any], user_key: str, *, keep_gone: bool = True,
) -> AgentWriteHooks:
    """What this API checks and adds around a save of ``body``: the MCP tools the build lets an agent attach, and
    the engine settings, role models, run gates, environment and owner team the body asks for."""

    async def check_mcp_tools(mcp_servers_with_tools: dict[str, dict[str, Any]]) -> None:
        await _refuse_unapproved_mcp_tools(services, mcp_servers_with_tools)

    async def document_fields(org_key: str, agent_key: str, stored: dict[str, Any] | None) -> dict[str, Any]:
        return await _agent_document_fields(request, services, org_key, agent_key, body, stored, user_key)

    async def checked(check: KnowledgeCheck, *args: object, **options: bool) -> Any:  # noqa: ANN401 - what `check` answers
        # Outside the try: trying again does not help a request with no organization or person.
        user_id, org_id = _get_user_context(request)["userId"], current_org_id()
        try:
            return await check(
                services["graph_provider"], *args, user_id, user_key, org_id, is_admin=is_request_admin(request), **options,
            )
        except Exception as e:
            error_class.mark_error(e, hide_text=True)  # the store's text can quote what was sent
            raise AgentError(
                "This agent's knowledge couldn't be checked, so it can't be saved right now. Please try again in a moment.",
                status_code=503,
            ) from e

    async def check_sources(incoming: dict[str, dict[str, Any]], stored_knowledge: list[Any], *, by_editor: bool) -> None:
        needs_access = by_editor and not is_request_admin(request)
        sources, nodes = await checked(sources_not_open_to, incoming, stored_knowledge, needs_access=needs_access)
        if sources:
            raise InvalidRequestError(f"Knowledge source(s) not found: {', '.join(sources)}.")
        if nodes:
            raise InvalidRequestError(f"Folder(s) or item(s) not found: {', '.join(nodes)}.")

    async def closed_sources(source_ids: list[str]) -> list[str]:
        return (await checked(sources_not_open_to, {cid: {} for cid in source_ids}, []))[0]

    not_brought_back = "This version searches a source that is gone or that you can't open, so it can't be brought back."

    async def check_limits(incoming: dict[str, dict[str, Any]], stored_knowledge: list[Any]) -> None:
        # The sources a save adds are not weighed here: check_sources or check_version_sources answers for them.
        if await checked(limits_widened_unseen, incoming, stored_knowledge):
            raise AgentError(
                "You can keep, reduce or remove what this agent searches in a source you can't open, not extend it. "
                "Load the agent again if it has changed."
                if keep_gone else not_brought_back,
                status_code=400,
            )

    async def check_version_sources(incoming: dict[str, dict[str, Any]], stored_knowledge: list[Any], *, by_editor: bool) -> None:
        if by_editor and not is_request_admin(request):
            # What the version adds goes by the rule of a save, its folders and records too.
            if any(await checked(sources_not_open_to, incoming, stored_knowledge, needs_access=True)):
                raise AgentError(not_brought_back, status_code=400)
            return
        # Only the sources: a folder or record the version was limited to may have gone for ordinary reasons.
        on_agent = {str(k.get("connectorId") or "").strip() for k in stored_knowledge if isinstance(k, dict)}
        if await closed_sources([cid for cid in incoming if cid not in on_agent]):
            raise AgentError(not_brought_back, status_code=400)

    async def keep_titles(incoming: dict[str, dict[str, Any]], stored_knowledge: list[Any]) -> None:
        # The nodes in the trash came to the editor left out (hide_gone_nodes): put them back. A rollback writes a stored
        # version, which no editor filtered: it stands as it is.
        if keep_gone:
            await keep_gone_nodes(services["graph_provider"], incoming, stored_knowledge, current_org_id())
        # A source the limit refuses this editor came to them without its saved titles: keep the stored ones.
        await keep_hidden_titles(
            services["graph_provider"], incoming, stored_knowledge, _get_user_context(request)["userId"],
            current_org_id(), is_admin=is_request_admin(request),
        )

    kept_sources: set[str] = set()  # over the tries of this one save

    async def bounded_knowledge(
        incoming: dict[str, dict[str, Any]], stored_knowledge: list[Any],
    ) -> dict[str, dict[str, Any]]:
        # Only a rollback writes a stored version (keep_gone is False).
        return await knowledge_to_save(
            request, services["graph_provider"], _get_user_context(request)["userId"], current_org_id(),
            incoming, stored_knowledge, restores_version=not keep_gone, kept_before=kept_sources,
        )

    return AgentWriteHooks(
        check_mcp_tools=check_mcp_tools, document_fields=document_fields, keep_hidden_titles=keep_titles,
        knowledge_to_save=bounded_knowledge if connection_limit(request.state.user) is not None else None,
        may_name_source=lambda connector_id: not connector_outside_connection(request, connector_id),
        check_sources=check_sources if keep_gone else check_version_sources,
        closed_sources=closed_sources,
        check_limits=check_limits,
    )


async def _agent_document_fields(
    request: Request,
    services: dict[str, Any],
    org_key: str,
    agent_key: str,
    body: dict[str, Any],
    stored: dict[str, Any] | None,
    user_key: str,
) -> dict[str, Any]:
    """The agent document fields a save of ``body`` sets: its engine settings, role models, run gates, environment
    and owner team, each checked. On a create (``stored`` None) only what the body sets, in stored form; on an
    update each field the body names, where an empty value clears the stored one."""
    fields: dict[str, Any] = {}
    engine_settings = await _agent_engine_settings(request, services, org_key, agent_key, body, stored)
    role_models = await _agent_role_models(services, agent_key, body)
    gates = _agent_gates(body)
    environment = _agent_environment(body)
    if stored is None:
        if engine_settings is not None and engine_settings.engine_profile is not None:
            fields[AGENT_ENGINE_PROFILE_FIELD] = engine_settings.engine_profile
            if engine_settings.model_account_id is not None:
                fields[AGENT_MODEL_ACCOUNT_FIELD] = engine_settings.model_account_id
        if role_models:
            fields[AGENT_ROLE_MODELS_FIELD] = role_models
        if gates:
            fields[AGENT_GATES_FIELD] = gates
        if environment:
            fields[AGENT_ENVIRONMENT_FIELD] = environment
        encode_agent_json_fields(fields)
        owner_team = await _owner_team(request, body, services, org_key, user_key)
        if owner_team is not None:
            fields[AGENT_OWNER_TEAM_FIELD] = owner_team
        return fields
    if engine_settings is not None:
        fields.update(engine_settings.document_fields())
    if role_models is not None:
        # An empty map clears the stored one: every sub-agent runs on its parent's model again.
        fields[AGENT_ROLE_MODELS_FIELD] = role_models or None
    if gates is not None:
        # An empty object clears them: the agent's runs are held to no gate of its own again.
        fields[AGENT_GATES_FIELD] = gates or None
    if environment is not None:
        # An empty object clears it: the agent's engine runs set nothing up again.
        fields[AGENT_ENVIRONMENT_FIELD] = environment or None
    if AGENT_OWNER_TEAM_FIELD in body:
        fields[AGENT_OWNER_TEAM_FIELD] = await _owner_team(request, body, services, org_key, user_key)
    return fields


async def _owner_team(
    request: Request, body: dict[str, Any], services: dict[str, Any], org_key: str, user_key: str
) -> str | None:
    """The ``ownerTeam`` a create or update asks for (CPD-9): a team of the org, given by an org admin or its OWNER."""
    try:
        return await owner_team_from(
            request, body.get(AGENT_OWNER_TEAM_FIELD), graph=services["graph_provider"], org_id=org_key, user_key=user_key
        )
    except OwnerTeamRefused as exc:
        if exc.reason_code == "owner_team_forbidden":
            raise PermissionDeniedError("make this team the agent's owner team") from exc
        raise InvalidRequestError(str(exc)) from exc


async def _create_agent(request: Request, planned: dict[str, Any] | None) -> dict[str, Any]:
    """Creates the agent ``planned`` describes (an import's body), else the request's body: owned by the caller,
    in the caller's org, whatever the body says. Answers the create route's response."""
    return await _create_content(request, origin="ui", planned=planned)


@router.post("/create", dependencies=[Depends(require_scopes(OAuthScopes.AGENT_WRITE))])
async def create_agent(request: Request) -> JSONResponse:
    """Create a new agent using graph-based architecture."""
    return await _create_from_body(request, origin="ui")



# Admins only: these answer "which agents still use this?" before an admin deletes a
# web search provider or a model, and they list every agent in the org by name and
# creator, private ones included. A member must not learn about agents they can't open.
@router.get(
    "/web-search-usage/{provider}",
    dependencies=[Depends(require_scopes(OAuthScopes.AGENT_READ)), Depends(require_admin_caller)],
)
async def get_web_search_provider_usage(request: Request, provider: str) -> JSONResponse:
    """Return agents in the org that use a specific web search provider. Admins only."""
    try:
        services = await get_services(request)
        user_context = _get_user_context(request)
        org_key = user_context["orgId"]

        provider = provider.strip().lower()
        if provider not in _SUPPORTED_WEB_SEARCH_PROVIDERS:
            return JSONResponse(
                status_code=200,
                content={"success": True, "agents": []},
            )

        agents = await services["graph_provider"].get_agents_by_web_search_provider(
            org_key, provider
        )

        return JSONResponse(
            status_code=200,
            content={"success": True, "agents": agents},
        )
    except HTTPException:
        raise
    except Exception as e:
        raise _route_failure(request, e, "check where this web search provider is used") from e


@router.get(
    "/model-usage/{model_key}",
    dependencies=[Depends(require_scopes(OAuthScopes.AGENT_READ)), Depends(require_admin_caller)],
)
async def get_model_usage(request: Request, model_key: str) -> JSONResponse:
    """Return agents in the org that use a specific AI model. Admins only."""
    try:
        services = await get_services(request)
        user_context = _get_user_context(request)
        org_key = user_context["orgId"]

        model_key = model_key.strip()
        if not model_key:
            return JSONResponse(
                status_code=200,
                content={"success": True, "agents": []},
            )

        agents = await services["graph_provider"].get_agents_by_model_key(
            org_key, model_key
        )

        return JSONResponse(
            status_code=200,
            content={"success": True, "agents": agents},
        )
    except HTTPException:
        raise
    except Exception as e:
        raise _route_failure(request, e, "check where this model is used") from e


# A hung graph or config store answers 503 + Retry-After here. Callers: the agent page and the gateway's update/delete
# pre-read (no Node limit; the browser waits 90 s) and the Slack Bot save's agent check (SLACK_BOT_AGENT_TIMEOUT_MS,
# 10 s), which this answers first on Neo4j/ArangoDB; PostgreSQL adds ABORT_TIMEOUT_S (5 s) for the rollback, so there
# Node gives up first with the same sentence.
# shortcut: a copy of code_graph's deadline guard with no env knob; fold into a shared deadline helper once one exists.
_AGENT_READ_S = 8.0


# agent:write is admitted too: the gateway may read the agent, as the caller, to decide which
# permission an update or delete needs, and a token allowed to change an agent may read it.
@router.get(
    "/{agent_id}",
    dependencies=[_AGENT_ID_LOG, Depends(require_scopes(OAuthScopes.AGENT_READ, OAuthScopes.AGENT_WRITE))],
)
async def get_agent(request: Request, agent_id: str) -> JSONResponse:
    """Get an agent by ID with enriched data; 503 + Retry-After when its reads take longer than ``_AGENT_READ_S``."""
    guard = asyncio.timeout(_AGENT_READ_S)
    try:
        # The store's own limit ends a second after the guard, so the guard (a 503) answers, not a store-side error.
        with store_deadline(time.monotonic() + _AGENT_READ_S + 1.0):
            async with guard:
                return await _get_agent(request, agent_id)
    except TimeoutError as exc:
        if not guard.expired():
            raise  # a step's own timeout, not this bound
        error_class.log_failure(request.app.container.logger(), "agent.read_deadline_exceeded", exc, include_error_text=False,
                                level=logging.WARNING, deadline_s=_AGENT_READ_S)
        raise HTTPException(status_code=HttpStatusCode.SERVICE_UNAVAILABLE.value, detail=DATABASE_UNREACHABLE,
                            headers={"Retry-After": "5"}) from None


async def _get_agent(request: Request, agent_id: str) -> JSONResponse:
    try:
        services = await get_services(request)
        user_context = _get_user_context(request)
        org_key = user_context["orgId"]

        user_doc = await _get_user_document(user_context["userId"], services["graph_provider"], services["logger"])

        perm = await check_agent_permission_or_503(services["graph_provider"], agent_id, user_doc["_key"], org_key)
        if not perm:
            raise AgentNotFoundError(agent_id)

        agent = await get_agent_or_503(services["graph_provider"], agent_id, org_key)
        if not agent:
            raise AgentNotFoundError(agent_id)
        try:
            versioning = await _versioning(AgentVersionStore(services["graph_provider"]), org_key, agent_id, agent)
        except Exception as e:
            # The builder still opens the draft; only its version summary is missing.
            services["logger"].warning(f"Versions of agent {agent_id} could not be read: {error_text(e)}")
            versioning = None

        agent.update(perm)
        await hide_names_the_viewer_cannot_open(
            services["graph_provider"], [agent.get("knowledge") or []], user_context["userId"], org_key,
            is_admin=is_request_admin(request),
        )
        await hide_sources_outside_connection(
            request, services["graph_provider"], [agent.get("knowledge") or []], user_context["userId"], org_key,
        )
        await hide_closed_own_collections(
            services["graph_provider"], [(agent.get("createdBy"), agent.get("knowledge") or [])], user_doc["_key"], org_key,
            services["logger"],
        )
        await hide_gone_nodes(services["graph_provider"], [agent.get("knowledge") or []], org_key, services["logger"])
        agent["skills"] = await _skills_as_the_caller_may_see_them(
            agent.get("skills") or [], user_doc["_key"], services["graph_provider"],
        )
        if versioning is not None:
            agent["versioning"] = versioning
        from app.edition_services import skills_shown_with_an_agent

        agent["skills"] = await skills_shown_with_an_agent(
            agent.get("skills") or [], org_key, user_doc["_key"], services["graph_provider"],
        )

        _mark_deprecated_tools(agent, services["logger"])

        # Enrich models with configurations
        await _enrich_agent_models(agent, services["config_service"], services["logger"])
        agent.pop("modelsEnriched", None)
        agent["webSearch"] = _format_web_search_for_response(agent.get("webSearch"))

        creator_key = agent.get("createdBy")
        if creator_key and creator_key != "system":
            creator_doc = await services["graph_provider"].get_document(
                str(creator_key), CollectionNames.USERS.value
            )
            if creator_doc and creator_doc.get("userId"):
                agent["createdBy"] = creator_doc["userId"]

        return JSONResponse(
            status_code=200,
            content={
                "status": "success",
                "message": "Agent retrieved successfully",
                "agent": agent,
            }
        )
    except HTTPException:
        raise
    except Exception as e:
        raise _route_failure(request, e, "load this agent") from e


async def _versioning(store: AgentVersionStore, org_key: str, agent_id: str, draft: dict[str, Any]) -> dict[str, Any]:
    """The builder's view of an agent's versions: the latest one, and whether the draft differs from it."""
    latest = await store.current(org_key, agent_id, draft)
    return {
        "latestVersion": latest.version,
        "latestDigest": latest.digest,
        "unpublishedChanges": await store.differs(org_key, latest, draft),
    }


async def _publish_draft(
    request: Request, services: dict[str, Any], org_key: str, agent_id: str, publisher: str, note: object,
) -> tuple[AgentVersion, bool]:
    """Freezes the agent as it is saved now as its next version; a draft equal to the latest publishes nothing."""
    graph = services["graph_provider"]
    draft = await get_agent_or_503(graph, agent_id, org_key)
    if not draft:
        raise AgentNotFoundError(agent_id)
    version, created = await AgentVersionStore(graph).publish(org_key, agent_id, draft, published_by=publisher, note=note)
    if created:
        await directory_events(request).agent_changed(org_key, agent_id, get_epoch_timestamp_in_ms())
    return version, created


async def _agent_access(request: Request, agent_id: str, *, edit: bool) -> tuple[dict[str, Any], dict[str, Any]]:
    """The caller's services and context once they may read (or, with ``edit``, change) the agent; else 404/403."""
    services = await get_services(request)
    user_context = _get_user_context(request)
    user_doc = await _get_user_document(user_context["userId"], services["graph_provider"], services["logger"])
    perm = await check_agent_permission_or_503(services["graph_provider"], agent_id, user_doc["_key"], current_org_id())
    if not perm:
        raise AgentNotFoundError(agent_id)
    if edit and not perm.get("can_edit", False):
        raise PermissionDeniedError("publish this agent (only its editors can)")
    return services, user_context


def _version_note(body: bytes) -> object:
    return _parse_request_body(body).get("note") if body else None


def _version_conflict() -> HTTPException:
    return HTTPException(status_code=409, detail="Another version was published at the same moment. Try again.")


@router.get("/{agent_id}/versions", dependencies=[Depends(require_scopes(OAuthScopes.AGENT_READ))])
async def list_agent_versions(request: Request, agent_id: str) -> JSONResponse:
    """An agent's published versions, newest first, without their definitions; and whether its draft differs."""
    try:
        services, user_context = await _agent_access(request, agent_id, edit=False)
        org_key = current_org_id()
        graph = services["graph_provider"]
        draft = await get_agent_or_503(graph, agent_id, org_key)
        if not draft:
            raise AgentNotFoundError(agent_id)
        store = AgentVersionStore(graph)
        versioning = await _versioning(store, org_key, agent_id, draft)
        versions = await store.history(org_key, agent_id)
        return JSONResponse(
            status_code=200,
            content={"versions": [v.summary() for v in versions], **versioning},
        )
    except HTTPException:
        raise
    except Exception as e:
        _log.error(f"Error listing agent versions: {error_text(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=action_failed("load this agent's versions")) from e


@router.get("/{agent_id}/versions/{version}", dependencies=[Depends(require_scopes(OAuthScopes.AGENT_READ))])
async def get_agent_version(request: Request, agent_id: str, version: int) -> JSONResponse:
    """One published version with the definition it froze."""
    try:
        services, user_context = await _agent_access(request, agent_id, edit=False)
        found = await AgentVersionStore(services["graph_provider"]).get(current_org_id(), agent_id, version)
        if found is None:
            raise HTTPException(status_code=404, detail="This agent has no such version")
        wire = found.wire()
        if wire["definition"].get("skills"):
            graph = services["graph_provider"]
            user_doc = await _get_user_document(user_context["userId"], graph, services["logger"])
            wire["definition"]["skills"] = await _skills_as_the_caller_may_see_them(
                [s for s in wire["definition"]["skills"] if isinstance(s, dict)],
                user_doc["_key"], graph,
            )
        # Records in the trash are left out here as in the draft and the list; the stored version keeps them.
        wire["definition"] = copy.deepcopy(wire["definition"])
        await hide_gone_nodes(
            services["graph_provider"], [wire["definition"].get("knowledge") or []], current_org_id(), services["logger"],
        )
        await _hide_frozen_names(request, services["graph_provider"], agent_id, wire["definition"], user_context["userId"])
        return JSONResponse(status_code=200, content={"version": wire})
    except HTTPException:
        raise
    except Exception as e:
        _log.error(f"Error reading agent version: {error_text(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=action_failed("load this version")) from e


@router.post("/{agent_id}/versions", dependencies=[Depends(require_scopes(OAuthScopes.AGENT_WRITE))])
async def publish_agent_version(request: Request, agent_id: str) -> JSONResponse:
    """Publishes the draft as the agent's next version (OWD-14). Chats run it at once; a schedule keeps the
    version it pinned until its owner moves it. Nothing to publish answers the latest version, 200."""
    try:
        services, user_context = await _agent_access(request, agent_id, edit=True)
        version, created = await _publish_draft(
            request, services, current_org_id(), agent_id, user_context["userId"],
            _version_note(await request.body()),
        )
        return JSONResponse(
            status_code=201 if created else 200,
            content={"version": version.summary(), "created": created},
        )
    except AgentVersionConflict as e:
        raise _version_conflict() from e
    except HTTPException:
        raise
    except Exception as e:
        _log.error(f"Error publishing agent: {error_text(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=action_failed("publish this agent")) from e


# What a rollback writes back over the draft: everything a version froze that a save can set. Owner, sharing,
# deletion and the owner team are the agent's identity, never part of a version, and are left as they are.
_DRAFT_SCALAR_FIELDS = (
    "name", "description", "startMessage", "systemPrompt", "instructions", "tags", "sendUserContext",
    "webSearch", "defaultReasoningEffort",
)
_DRAFT_LINKED_FIELDS = ("toolsets", "mcpServers", "knowledge", "skills")


async def _draft_body(services: dict[str, Any], definition: dict[str, Any], draft: dict[str, Any]) -> dict[str, Any]:
    """A save body that makes the draft ``definition``: every field it sets is named, and a field the draft has
    but the version does not is cleared, so nothing of the draft survives. Linked items are replaced whole."""
    body: dict[str, Any] = {
        field: definition.get(field) for field in _DRAFT_SCALAR_FIELDS if field in definition or field in draft
    }
    for field in _DRAFT_LINKED_FIELDS:
        body[field] = list(definition.get(field) or [])
    # The save path wants each model with whether it reasons, as the builder sends it; a version stores keys.
    models = {"models": list(definition.get("models") or [])}
    await _enrich_agent_models(models, services["config_service"], services["logger"])
    body["models"] = models["models"]
    # Engine settings and role models are read and checked only when one side has them (a loop agent reads no
    # engine ceiling); null and an empty map clear them.
    for field in AGENT_ENGINE_FIELDS:
        if definition.get(field) is not None or draft.get(field) is not None:
            body[field] = definition.get(field)
    if definition.get(AGENT_ROLE_MODELS_FIELD) or draft.get(AGENT_ROLE_MODELS_FIELD):
        body[AGENT_ROLE_MODELS_FIELD] = definition.get(AGENT_ROLE_MODELS_FIELD) or {}
    if definition.get(AGENT_GATES_FIELD) or draft.get(AGENT_GATES_FIELD):
        body[AGENT_GATES_FIELD] = definition.get(AGENT_GATES_FIELD) or {}
    if definition.get(AGENT_ENVIRONMENT_FIELD) or draft.get(AGENT_ENVIRONMENT_FIELD):
        body[AGENT_ENVIRONMENT_FIELD] = definition.get(AGENT_ENVIRONMENT_FIELD) or {}
    return body


@router.post(
    "/{agent_id}/versions/{version}/rollback", dependencies=[Depends(require_scopes(OAuthScopes.AGENT_WRITE))]
)
async def rollback_agent_version(request: Request, agent_id: str, version: int) -> JSONResponse:
    """Rolls the agent back to ``version``: the draft is rewritten to that version's
    definition, discarding unpublished changes, and then published as the next version. History only grows, and
    runs that recorded a later version still name what they ran.

    The draft is written first and the chosen version published only once it is written, so the live version
    never moves ahead of the draft and a later save cannot bring discarded edits back. A failure part-way
    leaves the live version as it was; the rollback rewrites whole sections, so trying again finishes it."""
    try:
        services, user_context = await _agent_access(request, agent_id, edit=True)
        org_key = current_org_id()
        graph = services["graph_provider"]
        store = AgentVersionStore(graph)
        target = await store.get(org_key, agent_id, version)
        if target is None:
            raise HTTPException(status_code=404, detail="This agent has no such version")
        draft = await get_agent_or_503(graph, agent_id, org_key)
        if not draft:
            raise AgentNotFoundError(agent_id)
        latest = await store.current(org_key, agent_id, draft)
        discarded = await store.differs(org_key, latest, draft)
        definition = await without_replaced_skills(graph, org_key, target.definition, target)
        note = _version_note(await request.body())
        try:
            await _write_draft(request, agent_id, await _draft_body(services, definition, draft), keep_gone=False)
        except HTTPException:
            raise
        except Exception as e:
            _log.error(f"Rolling agent {agent_id} back to version {version} failed writing its draft: {error_text(e)}", exc_info=True)
            raise HTTPException(
                status_code=500,
                detail="The rollback did not finish and the live version is unchanged. Try again.",
            ) from e
        if not await get_agent_or_503(graph, agent_id, org_key):
            raise AgentNotFoundError(agent_id)
        # The version chosen, not the draft read back: another editor's save landing in between stays their
        # unpublished draft instead of being published in this caller's name.
        chosen = {k: v for k, v in definition.items() if k != REPLACED_SKILLS_FIELD}
        published, created = await store.publish(
            org_key, agent_id, chosen,
            published_by=user_context["userId"], note=note,
            source=VersionSource.ROLLBACK, rolled_back_from=version,
        )
        if created:
            await directory_events(request).agent_changed(org_key, agent_id, get_epoch_timestamp_in_ms())
        return JSONResponse(
            status_code=201 if created else 200,
            content={
                "version": published.summary(),
                "created": created,
                # The draft's edits that were never published, now gone, so a later save cannot bring them back.
                "discardedUnpublishedChanges": discarded,
            },
        )
    except AgentVersionConflict as e:
        raise _version_conflict() from e
    except HTTPException:
        raise
    except Exception as e:
        _log.error(f"Error rolling back agent: {error_text(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=action_failed("roll back this agent")) from e


def _first_problem(error: ValidationError) -> str:
    first = error.errors()[0]
    where = ".".join(str(part) for part in first.get("loc", ())) or "document"
    return f"{where}: {first.get('msg', 'not valid')}"


async def _hide_frozen_names(
    request: Request, graph: IGraphDBProvider, agent_id: str, definition: dict[str, Any], user_id: str,
) -> None:
    """A frozen definition's sources, named only where their connector's limit, as it is now, admits the reader, and a
    collection in the reader's own agent only while they can open it."""
    knowledge = definition.get("knowledge") or []
    await with_current_limits(graph, knowledge)
    await hide_names_the_viewer_cannot_open(
        graph, [knowledge], user_id, current_org_id(), is_admin=is_request_admin(request),
    )
    agent = await graph.get_document(agent_id, CollectionNames.AGENT_INSTANCES.value, raise_on_error=True)
    user_doc = await _get_user_document(user_id, graph, _log)
    await hide_closed_own_collections(
        graph, [((agent or {}).get("createdBy"), knowledge)], user_doc["_key"], current_org_id(), _log,
    )
    await hide_sources_outside_connection(request, graph, [knowledge], user_id, current_org_id())


async def _exported_definition(
    store: AgentVersionStore, org_key: str, agent_id: str, draft: dict[str, Any], version: str | None,
) -> tuple[dict[str, Any], int | None, str | None]:
    """The definition an export carries: the latest published version by default, a named one, or the draft."""
    if version == "draft":
        return agent_definition(draft), None, None
    if version is None:
        found = await store.current(org_key, agent_id, draft)
    else:
        if not version.isdigit() or int(version) < 1:
            raise InvalidRequestError("version is a published version number or 'draft'")
        found = await store.get(org_key, agent_id, int(version))
        if found is None:
            raise HTTPException(status_code=404, detail="This agent has no such version")
    return found.definition, found.version, found.digest


@router.get("/{agent_id}/export", dependencies=[Depends(require_scopes(OAuthScopes.AGENT_READ))])
async def export_agent(request: Request, agent_id: str, version: str | None = None) -> JSONResponse:
    """The agent in its portable form (C4.08), for whoever may read it: every reference by name, no id, credential
    or sharing. Node wraps it with the agent's policy layer into the export document."""
    try:
        services, user_context = await _agent_access(request, agent_id, edit=False)
        org_key = current_org_id()
        graph = services["graph_provider"]
        draft = await get_agent_or_503(graph, agent_id, org_key)
        if not draft:
            raise AgentNotFoundError(agent_id)
        definition, number, digest = await _exported_definition(
            AgentVersionStore(graph), org_key, agent_id, draft, version,
        )
        # A source hidden from the reader is named by its id, which the portable form leaves out as a gone source.
        definition = copy.deepcopy(definition)
        await _hide_frozen_names(request, graph, agent_id, definition, user_context["userId"])
        llm_entries = await configured_llm_entries(services["config_service"], fresh=True)
        try:
            agent = portable_agent(definition, llm_entries)
        except ValueError as e:
            problem = _first_problem(e) if isinstance(e, ValidationError) else str(e)
            raise HTTPException(
                status_code=422, detail=f"This agent's settings cannot be exported ({problem})",
            ) from e
        return JSONResponse(status_code=200, content={
            "agent": agent,
            "source": {"agentVersion": number, "digest": digest},
            "excluded": excluded_of(draft, definition),
        })
    except HTTPException:
        raise
    except Exception as e:
        _log.error(f"Error exporting agent: {error_text(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=action_failed("export this agent")) from e


async def _import_catalog(
    services: dict[str, Any], org_key: str, user_id: str, *, is_admin: bool = False,
) -> ImportCatalog:
    """What the importer can bind to: the configured models, and the actions, MCP servers and sources they see.
    A store that cannot be read fails the import rather than reading as 'nothing here'."""
    from app.agents.mcp.service import load_visible_instances
    from app.agents.toolset_store import load_user_instances
    from app.edition_config import load_instances_for_mutation

    config = services["config_service"]
    llm_entries, org_toolsets, own_toolsets, mcp_instances, connectors = await asyncio.gather(
        configured_llm_entries(config, fresh=True),
        load_instances_for_mutation(org_key, config),
        load_user_instances(config, org_key, user_id),
        load_visible_instances(config, org_key, user_id),
        services["graph_provider"].get_user_connector_instances(
            collection=CollectionNames.APPS.value, user_id=user_id, org_id=org_key,
            team_scope=ConnectorScope.TEAM.value, personal_scope=ConnectorScope.PERSONAL.value,
            # A member binds, and is told of, only the connectors their limit admits; an admin sees every one.
            apply_access_limit=not is_admin,
        ),
    )
    return ImportCatalog(
        llm_entries=llm_entries,
        # The org-wide loader is an extension point and may return more than this org's instances (it is what a
        # save writes back), so the catalog keeps only the importer's org's.
        toolset_instances=[*(ts for ts in org_toolsets if ts.get("orgId") == org_key), *own_toolsets],
        mcp_instances=mcp_instances,
        connectors=list(connectors or []),
    )


_DRAFTED_MCP_LIST_SECONDS = 10.0


async def _mcp_tool_list(instance: dict[str, Any], user_id: str, config: Any) -> list[dict[str, Any]] | None:  # noqa: ANN401
    """The tools ``instance`` offers ``user_id`` (the tool cache first, then one bounded discovery, as the MCP
    listing does), or None when they cannot be known: not signed in, unreachable, too slow."""
    from app.agents.mcp import service as mcp_service
    from app.agents.mcp.discovery import (
        cached_tools_for_owner,
        discover_tools_for_owner,
    )

    try:
        auth = await mcp_service.resolve_effective_user_auth(instance, user_id, config)
        if auth is None or (auth != {} and not auth.get("isAuthenticated")):
            return None
        owner = mcp_service.credential_owner_id(instance, user_id)
        cached = await cached_tools_for_owner(instance, auth, owner, config)
        if cached is not None:
            tools = cached[0]
        else:
            tools, _ = await asyncio.wait_for(
                discover_tools_for_owner(instance, auth, owner, config), timeout=_DRAFTED_MCP_LIST_SECONDS,
            )
    except Exception as e:
        _log.info(f"Couldn't list the tools of MCP instance {instance.get('_id')} for a drafted agent: {error_text(e)}")
        return None
    return [{"name": t.name, "fullName": t.namespaced_name, "description": t.description or ""} for t in tools]


async def _drafted_tool_lists(
    request: Request, config: Any, plan: ImportPlan, catalog: ImportCatalog, user_id: str,  # noqa: ANN401
) -> tuple[dict[str, list[dict[str, Any]] | None], dict[str, list[dict[str, Any]] | None]]:
    """The real tool lists a drafted agent's tools are held to (UI-ADOPT2): each named toolset type's from the
    toolset registry (a type it does not know offers none; no registry: unknown), and each bound MCP instance's
    that names its tools."""
    registry = getattr(request.app.state, "toolset_registry", None)
    toolset_tools: dict[str, list[dict[str, Any]] | None] = {}
    for ts in plan.body.get("toolsets") or []:
        kind = str(ts.get("name") or "").lower()
        if not ts.get("tools") or kind in toolset_tools:
            continue
        if registry is None:
            toolset_tools[kind] = None
            continue
        metadata = registry.get_toolset_metadata(kind) or {}
        offered = [] if metadata.get("isInternal") else [t for t in metadata.get("tools") or [] if isinstance(t, dict)]
        toolset_tools[kind] = [
            {"name": str(t.get("name") or ""), "fullName": f"{kind}.{t.get('name')}", "description": str(t.get("description") or "")}
            for t in offered if t.get("name")
        ]
    instances = {str(i.get("_id")): i for i in catalog.mcp_instances}
    wanted = [
        s["instanceId"] for s in plan.body.get("mcpServers") or []
        if s.get("allTools") is not True and s.get("tools") and s.get("instanceId") in instances
    ]
    lists = await asyncio.gather(*(_mcp_tool_list(instances[i], user_id, config) for i in wanted))
    return toolset_tools, dict(zip(wanted, lists))


@router.post("/import", dependencies=[Depends(require_scopes(OAuthScopes.AGENT_WRITE))])
async def import_agent(request: Request) -> JSONResponse:
    """Creates a new agent from a portable form (C4.08), as the create route does: owned by the caller, in the
    caller's org, shared with no one, nothing taken from the document but the portable fields. Each name binds to
    the one object of the importer's that carries it; the rest is left out and listed in ``rebind``. ``bind:
    sole_instance`` (an agent drafted in chat, ADR-AGB-01) also binds an action named without an instance to the
    importer's one instance of its type."""
    try:
        body = _parse_request_body(await request.body())
        unknown = sorted(set(body) - {"agent", "bind"})
        if unknown or not isinstance(body.get("agent"), dict) or body.get("bind", "named") not in ("named", "sole_instance"):
            raise InvalidRequestError("the body is {'agent': <portable agent>, 'bind'?: 'named' | 'sole_instance'}")
        services = await get_services(request)
        user_context = _get_user_context(request)
        catalog = await _import_catalog(
            services, current_org_id(), user_context["userId"], is_admin=is_request_admin(request),
        )
        # As the save would refuse it, a source outside the calling app's limit binds as one that does not exist.
        catalog = replace(catalog, connectors=connectors_inside_connection(request, catalog.connectors))
        try:
            plan = plan_import(body["agent"], catalog, sole_instance=body.get("bind") == "sole_instance")
        except ValueError as e:
            # A schema mismatch, or an environment the agents API would refuse (a secret-looking variable).
            problem = _first_problem(e) if isinstance(e, ValidationError) else str(e)
            raise InvalidRequestError(f"this is not an agent export ({problem})") from e
        if body.get("bind") == "sole_instance":
            # A model wrote this draft's tool names: each is held to what its action or server really offers.
            toolset_tools, mcp_tools = await _drafted_tool_lists(
                request, services["config_service"], plan, catalog, user_context["userId"],
            )
            check_drafted_tools(plan, toolset_tools=toolset_tools, mcp_tools=mcp_tools)
        created = await _create_agent(request, plan.body)
        agent = created["agent"]
        linked = [str(s.get("name")) for s in agent.get("skills") or [] if isinstance(s, dict)]
        return JSONResponse(status_code=201, content={
            "agent": {"_key": agent["_key"], "name": agent["name"]},
            "bound": plan.bound,
            "rebind": [*plan.rebind, *unlinked_skills(plan.body["skills"], linked)],
            "warnings": created.get("warnings"),
        })
    except HTTPException:
        raise
    except Exception as e:
        _log.error(f"Error importing agent: {error_text(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=action_failed("import this agent")) from e


async def require_agent_execute_for_named_agents(request: Request, agent_id: str) -> None:
    """Ask an OAuth token for `agent:execute` unless the agent is the universal one.

    Node's conversation routes (agent chat mode, `conversation:chat`) run the
    universal agent through these routes with the caller's token, so the route
    admits `conversation:chat` too. A named Agent Builder agent still needs
    `agent:execute`. Session and service tokens are not scope-restricted here.
    """
    if agent_id == UNIVERSAL_AGENT_ID:
        return
    if token_lacks_scope(getattr(request.state, "user", None), OAuthScopes.AGENT_EXECUTE):
        raise HTTPException(
            status_code=403,
            detail=f"Insufficient scope. Required: {OAuthScopes.AGENT_EXECUTE.value}",
        )


# Node's run admission and first-send check (HarnessAgentAccessPolicy, ACCESS_CHECK_TIMEOUT_MS 10 s, one budget for both
# attempts) waits on this before any stream opens: a hung store answers 503 + Retry-After here first on Neo4j/ArangoDB;
# PostgreSQL adds ABORT_TIMEOUT_S (5 s) for the rollback. Covers the MCP listing too (its own 5 s bound sits inside).
# shortcut: a copy of code_graph's deadline guard with no env knob; fold into a shared deadline helper once one exists.
_RUN_DEFINITION_S = 8.0


@router.get(
    "/{agent_id}/run-definition",
    # The stream's own rule (main #4220): the universal agent with conversation:chat, a named one with agent:execute.
    dependencies=[
        Depends(require_scopes(OAuthScopes.AGENT_EXECUTE, OAuthScopes.CONVERSATION_CHAT)),
        Depends(require_agent_execute_for_named_agents),
        Depends(require_identified_caller),
    ],
)
async def get_agent_run_definition(
    request: Request, agent_id: str, version: Annotated[int | None, Query(ge=1, le=2**31 - 1)] = None,
    *, first_use: Annotated[bool, Query(alias="mcpFirstUse")] = False,
    actions_off: Annotated[bool, Query(alias="actionsOff")] = False,
    mcp_names: Annotated[str, Query(alias="mcpNames")] = "",
) -> JSONResponse:
    """What this agent grants a run by the caller, for Node's durable-run admission.

    ``version`` names the published version a schedule pinned (OWD-14); absent, the latest. The
    definition's ``definitionVersion`` is that version's number. A pinned version the store does not hold (not
    yet migrated, a graph restored without it) answers the latest one instead, made from the live agent if the
    agent has none: a run that ran before versions is never refused for a missing version.

    ``mcpFirstUse`` (ADR-OWD-07 D-LAZY-2): Node's claim is for a worker that lists each MCP server at the run's first use
    of it, so nothing here lists one. A saved agent's servers grant their attached tools unpinned; its ``allTools``
    servers and the default chat's are granted whole (``atFirstUse``); under an edition's approval gate the stored approvals are pinned, as
    before. Absent (an older worker): the listing pins what the servers offer now, as before.

    ``actionsOff``: the turn switched Actions off. The default chat's definition is built without its toolsets, API
    toolsets and MCP servers, so none of their configuration is read; a saved agent's is unchanged (the grant drops
    them in Node).

    ``mcpNames`` (with ``mcpFirstUse``): the MCP tools the turn picked, by full name, comma-separated (``true``: too many
    to send). Each server granted whole that one is named after also names its tools, from this sign-in's stored
    catalog; only such a server with nothing stored is listed.

    Execute-scoped: an ``agent:execute``-only token may run an agent without
    being able to read its full definition (prompts, sharing). Access is the
    chat route's: an identified, live person whom ``check_agent_permission``
    admits; no access is a 404.
    """
    guard = asyncio.timeout(_RUN_DEFINITION_S)
    try:
        # The store's own limit ends a second after the guard, so the guard (a 503) answers, not a store-side error.
        with store_deadline(time.monotonic() + _RUN_DEFINITION_S + 1.0):
            async with guard:
                return await _get_agent_run_definition(
                    request, agent_id, version, first_use=first_use, actions_off=actions_off, mcp_names=mcp_names,
                )
    except TimeoutError as exc:
        if not guard.expired():
            raise  # a step's own timeout, not this bound
        error_class.log_failure(request.app.container.logger(), "agent.run_definition_deadline_exceeded", exc,
                                include_error_text=False, level=logging.WARNING, deadline_s=_RUN_DEFINITION_S)
        raise HTTPException(status_code=HttpStatusCode.SERVICE_UNAVAILABLE.value, detail=DATABASE_UNREACHABLE,
                            headers={"Retry-After": "5"}) from None


async def _get_agent_run_definition(
    request: Request, agent_id: str, version: int | None, *, first_use: bool, actions_off: bool, mcp_names: str,
) -> JSONResponse:
    from app.agents.agent_loop.skills.bundle_source import GraphSkillSource
    from app.agents.mcp.service import is_mcp_enabled
    from app.agents.run_definition import (
        build_run_definition,
        pin_skill_content,
        with_offered_skills,
    )
    from app.harness.assembly.descriptor_pins import ToolDescriptors
    from app.harness.mcp_hub.run_pinning import McpListing, mcp_run_pinning
    from app.harness.mcp_hub.settings import hub_enabled as mcp_hub_enabled
    from app.harness.supply_chain.skills import SkillTrust
    from app.services.featureflag.platform_settings import is_actions_enabled

    try:
        services = await get_services(request)
        graph_provider = services["graph_provider"]
        config_service = services["config_service"]
        user_context = _get_user_context(request)
        refuse_unidentified_caller(user_context)
        org_key = current_org_id()

        if agent_id == ASSISTANT_AGENT_KEY:
            definition = await _assistant_run_definition(
                request, services, user_context, first_use=first_use, actions_off=actions_off,
                mcp_names=[name for name in mcp_names.split(",") if name],
            )
            return JSONResponse(
                status_code=200,
                content={"definition": definition.model_dump(by_alias=True, mode="json"), AGENT_OWNER_TEAM_FIELD: None},
            )

        agent = await get_agent_or_503(graph_provider, agent_id, org_key)
        if not agent:
            raise AgentNotFoundError(agent_id)
        await _assert_agent_belongs_to_caller_org(agent, graph_provider, org_key, agent_id)
        user_doc = await _get_user_document(user_context["userId"], graph_provider, services["logger"])
        _require_live_person(user_doc)
        if not await check_agent_permission_or_503(graph_provider, agent_id, user_doc["_key"], org_key):
            raise AgentNotFoundError(agent_id)
        if agent.get("mcpServersUnavailable"):
            # The empty list is a failed read, not the agent's: the run (and a first version made from it) would lack its servers.
            raise HTTPException(
                status_code=HttpStatusCode.SERVICE_UNAVAILABLE.value, detail=DATABASE_UNREACHABLE, headers={"Retry-After": "5"},
            )
        # Whose own skills the run is offered when the agent assigns none (FIX-SKILLS).
        viewers = (user_context["userId"], user_doc.get("_key"))

        store = AgentVersionStore(graph_provider)
        pinned = await store.get(org_key, agent_id, version) if version is not None else None
        if pinned is None:
            pinned = await store.current(org_key, agent_id, agent)
            if version is not None:
                _log.warning(
                    "agent.version_unavailable agentKey=%s pinned=%s used=%s", agent_id, version, pinned.version,
                )
        agent = await without_replaced_skills(graph_provider, org_key, pinned_agent(agent, pinned), pinned)
        actions_enabled, mcp_enabled, owner = await asyncio.gather(
            is_actions_enabled(config_service), is_mcp_enabled(config_service), _owner_user_id(agent, graph_provider)
        )
        await _enrich_agent_models(agent, config_service, services["logger"])
        if mcp_enabled and agent.get("mcpServers"):
            usable = await usable_mcp_servers(
                agent["mcpServers"], config_service, org_key, user_context["userId"], agent=agent, agent_id=agent_id,
            )
            agent = {**agent, "mcpServers": usable}
        pinning = await mcp_run_pinning(org_key, config_service, hub=mcp_hub_enabled(harness=True))
        if first_use and mcp_enabled:
            agent = await _with_all_tools_servers(agent, pinning, ToolDescriptors(config_service))
        if agent.get("toolsets"):
            owner_of_sign_ins = agent_id if agent.get("isServiceAccount") else user_context["userId"]
            agent = {**agent, "toolsets": await signed_in_first(agent["toolsets"], config_service, owner_of_sign_ins)}
        definition = build_run_definition(
            agent,
            agent_key=agent_id,
            definition_version=pinned.version,
            actions_enabled=actions_enabled,
            mcp_enabled=mcp_enabled,
            web_search_provider=_parse_web_search(agent.get("webSearch")),
        )
        definition = definition.model_copy(
            update={"owner": owner, "owner_published": owner is not None and pinned.published_by == owner}
        )
        definition = await with_offered_skills(
            definition, graph_provider, org_key, viewers, enabled=await _skills_on(config_service),
            replaced=agent.get(REPLACED_SKILLS_FIELD) or (),
        )
        definition = await pin_skill_content(
            definition, GraphSkillSource(graph_provider), org_key, trust=SkillTrust(config_service)
        )
        servers = [server for server in agent.get("mcpServers") or [] if server.get("instanceId")]

        async def list_servers() -> McpListing:
            failures: list[dict[str, Any]] = []
            live, answered = await _live_mcp_listing(
                servers, config_service, user_context, user_doc, services["logger"],
                agent_id=agent_id, is_service_account=bool(agent.get("isServiceAccount", False)),
                failures=failures,
            )
            return McpListing(live, answered, failures)

        listing_due = not first_use and mcp_enabled and bool(servers) and bool(definition.mcp_servers)
        definition = await pinning.agent_definition(
            definition, ToolDescriptors(config_service), list_servers if listing_due else None
        )
        return JSONResponse(
            status_code=200,
            content={
                "definition": definition.model_dump(by_alias=True, mode="json"),
                # The control plane's AgentDirectory.ownerTeam (CPD-9); beside the definition, whose schema is closed.
                AGENT_OWNER_TEAM_FIELD: agent.get(AGENT_OWNER_TEAM_FIELD),
            },
        )
    except HTTPException:
        raise
    except Exception as e:
        _log.error(f"Error resolving agent run definition: {error_text(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=action_failed("load this agent")) from e


async def _with_all_tools_servers(
    agent: dict[str, Any], pinning: "McpRunPinning", descriptors: "ToolDescriptors",
) -> dict[str, Any]:
    """The agent with each ``allTools`` server granted as the default chat's servers are: whole at first use, or the
    approved tools under an edition's approval gate. A server granted whole keeps its saved list, which is what a turn
    that names its tools may choose from."""
    servers = agent.get("mcpServers") or []
    every = [server for server in servers if server.get("allTools") is True and server.get("instanceId")]
    if not every:
        return agent
    named, _ = await pinning.assistant_servers(every, descriptors, first_use=True, list_servers=None)
    granted = {
        server["instanceId"]: {**server, "tools": saved.get("tools") or []} if server.get("atFirstUse") else server
        for saved, server in zip(every, named, strict=True)
    }
    return {**agent, "mcpServers": [granted.get(server.get("instanceId"), server) for server in servers]}


async def _assistant_run_definition(
    request: Request, services: dict[str, Any], user_context: dict[str, Any], *, first_use: bool = False,
    actions_off: bool = False,
    mcp_names: list[str] | None = None,
) -> AgentRunDefinition:
    """The system assistant definition (ASSIST1): what Universal Agent Mode gives this caller now, from the same
    source (``get_assistant_agent``) and through the same projection as a saved agent's. The route's scope rule is the
    agent chat route's, so a token that may use Universal Agent Mode may admit it durably, and no other."""
    from app.agents.agent_loop.skills.bundle_source import GraphSkillSource
    from app.agents.mcp.service import is_mcp_enabled
    from app.agents.run_definition import (
        build_run_definition,
        pin_skill_content,
        pin_tool_descriptors,
        with_offered_skills,
    )
    from app.harness.assembly.descriptor_pins import ToolDescriptors
    from app.harness.mcp_hub.run_pinning import (
        McpListing,
        mcp_run_pinning,
        name_first_use_servers,
    )
    from app.harness.mcp_hub.settings import hub_enabled as mcp_hub_enabled
    from app.harness.supply_chain.skills import SkillTrust
    from app.services.featureflag.platform_settings import is_actions_enabled

    logger = services["logger"]
    graph_provider = services["graph_provider"]
    config_service = services["config_service"]
    actions_enabled, mcp_enabled, user_doc = await asyncio.gather(
        is_actions_enabled(config_service),
        is_mcp_enabled(config_service),
        _get_user_document(user_context["userId"], graph_provider, logger),
    )
    _require_live_person(user_doc)
    # As in the chat route: without `agent:execute` the assistant acts in no connected app.
    actions_off = actions_off or token_lacks_scope(getattr(request.state, "user", None), OAuthScopes.AGENT_EXECUTE)
    if actions_off:
        # The turn switched Actions off (``actionsOff``): its toolsets, API toolsets and MCP servers are not granted,
        # so none of their configuration or credentials is read, and an unreadable one cannot refuse the run.
        actions_enabled = mcp_enabled = False
    assistant, _ = await get_assistant_agent(
        user_context["userId"], current_org_id(), config_service, graph_provider,
        getattr(request.app.state, "toolset_registry", None), logger,
        actions_enabled=actions_enabled, mcp_enabled=mcp_enabled, user_doc=user_doc, api_toolsets=not actions_off,
    )
    servers = list(assistant.get("mcpServers") or [])
    listed = list(servers)

    async def list_servers(only: set[str] | None = None) -> McpListing:
        failures: list[dict[str, Any]] = []
        live, answered = await _live_mcp_listing(
            listed if only is None else [server for server in listed if server.get("instanceId") in only],
            config_service, user_context, user_doc, logger, failures=failures, stored_first=only is not None,
        )
        return McpListing(live, answered, failures)

    pinning = await mcp_run_pinning(current_org_id(), config_service, hub=mcp_hub_enabled(harness=True))
    servers, descriptors = await pinning.assistant_servers(
        servers,
        ToolDescriptors(config_service),
        first_use=first_use,
        list_servers=list_servers if servers and mcp_enabled else None,
    )
    if first_use and mcp_names and mcp_enabled:
        servers = await name_first_use_servers(servers, descriptors, mcp_names, list_servers)
    web_search = await resolve_web_search(config_service, logger)
    definition = build_run_definition(
        {**assistant, "mcpServers": servers},
        agent_key=ASSISTANT_AGENT_KEY,
        actions_enabled=actions_enabled,
        mcp_enabled=mcp_enabled,
        web_search_provider=web_search["provider"] if web_search else None,
    )
    definition = await with_offered_skills(
        definition,
        graph_provider,
        current_org_id(),
        (user_context["userId"], user_doc.get("_key")),
        enabled=await _skills_on(config_service),
    )
    definition = await pin_skill_content(
        definition, GraphSkillSource(graph_provider), current_org_id(), trust=SkillTrust(config_service)
    )
    return await pin_tool_descriptors(definition, descriptors, mcp_approvals=True)


async def _skills_on(config_service: ConfigurationService) -> bool:
    """Both skills gates the loop reads (``SkillsSource``): the deployment's switch and the org's Labs flag."""
    from app.agents.agent_loop.skills_wiring import skills_enabled
    from app.services.featureflag.platform_settings import is_skills_enabled

    return skills_enabled() and await is_skills_enabled(config_service)


async def _live_mcp_listing(
    servers: list[dict[str, Any]],
    config_service: ConfigurationService,
    user_context: dict[str, Any],
    user_doc: dict[str, Any],
    logger: Logger,
    *,
    agent_id: str = ASSISTANT_AGENT_KEY,
    is_service_account: bool = False,
    failures: list[dict[str, Any]] | None = None,
    stored_first: bool = False,
) -> tuple[dict[str, dict[str, str]], frozenset[str]]:
    """The assistant's MCP tools as a durable run's claim will discover them for this caller now, and the servers
    whose listing answered: the same credential path (the caller's own records) and the same discovery
    (``MCPToolProvider``, through the hub where it governs harness runs), bounded for admission. ``failures``, when
    given, receives why each server's listing named nothing (``{instanceId, reason}``, never a credential).
    ``stored_first``: a server this sign-in has a stored catalog of is named by it, with no digest, and not listed."""
    from app.agents.agent_loop.context import AgentContext
    from app.agents.agent_loop.mcp_known import stored_tool_names
    from app.agents.agent_loop.mcp_tool_loader import MCPToolProvider
    from app.agents.mcp.failure import MCPFailureReason

    user_id = user_context["userId"]
    # The chat route's credential owner: a service-account agent's own records, else the caller's.
    owner = agent_id if is_service_account else user_id
    blocked: list[dict[str, Any]] = []
    configs, configured, _, _ = await _resolve_mcp_server_configs(
        config_service,
        servers,
        org_id=current_org_id(),
        credential_lookup_id=owner,
        executing_user_id=user_id,
        agent_id=agent_id,
        is_service_account=is_service_account,
        logger=logger,
        blocked=blocked,
    )
    if failures is not None:
        # A server whose sign-in went missing between the assistant's read and this one is never listed.
        failures.extend(
            {
                "instanceId": entry["instanceId"],
                "reason": (
                    MCPFailureReason.UNAUTHORIZED if entry["problem"] == "not_connected" else MCPFailureReason.ERROR
                ).value,
            }
            for entry in blocked
        )
    if not configured:
        return {}, frozenset()
    context = AgentContext(
        org_id=current_org_id(),
        user_id=user_id,
        user_email=user_doc.get("email") or "",
        credential_owner=owner,
        config_service=config_service,
        logger=logger,
        mcp_servers=configured,
        mcp_server_configs=configs,
        harness_run=True,
    )
    try:
        named = await stored_tool_names(context) if stored_first else {}
        context.mcp_servers = [server for server in configured if server["instanceId"] not in named]
        live, answered = await MCPToolProvider().live_listing(context) if context.mcp_servers else ({}, frozenset())
        listed = {**live, **{instance: dict.fromkeys(names, "") for instance, names in named.items()}}, answered
    finally:
        await context.close_credentials()
    if failures is not None:
        failures.extend(
            {"instanceId": failure.get("instanceId"), "reason": failure.get("reason"),
             **({"tools": list(failure["tools"])} if isinstance(failure.get("tools"), list) else {})}
            for failure in context.mcp_tool_load_failures
        )
    return listed


# Node also lists deleted agents here to filter archived-chat search (conversation:read).
@router.get("/", dependencies=[Depends(require_scopes(OAuthScopes.AGENT_READ, OAuthScopes.CONVERSATION_READ))])
async def get_agents(
    request: Request,
    page: int = Query(1, ge=1, description="Page number (1-based)"),
    limit: int = Query(20, ge=1, le=200, description="Items per page"),
    search: str | None = Query(None, description="Search by name/description/tags"),
    sort_by: str = Query("updatedAtTimestamp", description="Field to sort by"),
    sort_order: str = Query("desc", pattern="^(asc|desc)$", description="Sort order"),
    is_deleted: bool = Query(False, alias="isDeleted", description="When true, return only soft-deleted agents",),
) -> JSONResponse:
    """Get all agents with pagination and search"""
    try:
        services = await get_services(request)
        user_context = _get_user_context(request)
        org_key = user_context["orgId"]

        user_doc = await _get_user_document(user_context["userId"], services["graph_provider"], services["logger"])
        user_key = user_doc["_key"]

        # Delegate pagination/search/sort to graph provider
        result = await await_or_503(services["graph_provider"].get_all_agents(
            user_key,
            org_key,
            page=page,
            limit=limit,
            search=search,
            sort_by=sort_by,
            sort_order=sort_order,
            is_deleted=is_deleted,
            raise_on_error=True,
        ))

        # Providers return either a simple list (backward-compat) or a dict with agents and totalItems
        if isinstance(result, list):
            agents = result
            total_items = len(agents)
        else:
            agents = result.get("agents", [])
            total_items = int(result.get("totalItems", len(agents)))

        await hide_names_the_viewer_cannot_open(
            services["graph_provider"],
            [agent.get("knowledge") or [] for agent in agents if isinstance(agent, dict)],
            user_context["userId"],
            org_key,
            is_admin=is_request_admin(request),
        )
        await hide_sources_outside_connection(
            request,
            services["graph_provider"],
            [agent.get("knowledge") or [] for agent in agents if isinstance(agent, dict)],
            user_context["userId"],
            org_key,
        )
        await hide_closed_own_collections(
            services["graph_provider"],
            [(agent.get("createdBy"), agent.get("knowledge") or []) for agent in agents if isinstance(agent, dict)],
            user_key,
            org_key,
            services["logger"],
        )
        await hide_gone_nodes(
            services["graph_provider"],
            [agent.get("knowledge") or [] for agent in agents if isinstance(agent, dict)],
            org_key,
            services["logger"],
        )

        creator_keys = {
            str(agent["createdBy"])
            for agent in agents
            if isinstance(agent, dict)
            and agent.get("createdBy")
            and agent.get("createdBy") != "system"
        }
        creators_by_key: dict[str, dict] = {}
        if creator_keys:
            creator_docs = await services["graph_provider"].get_nodes_by_field_in(
                CollectionNames.USERS.value,
                "id",
                list(creator_keys),
                return_fields=["id", "userId"],
            )
            for doc in creator_docs or []:
                if doc.get("id") and doc.get("userId"):
                    creators_by_key[str(doc["id"])] = doc

        for agent in agents:
            if not isinstance(agent, dict):
                continue
            agent["webSearch"] = _format_web_search_for_response(agent.get("webSearch"))
            # Cheap derived flag (no etcd lookup needed here); full model
            # enrichment only happens on the single-agent GET endpoint.
            agent["usesOrgDefault"] = not agent.get("models")
            creator_key = agent.get("createdBy")
            if creator_key and creator_key != "system":
                creator_doc = creators_by_key.get(str(creator_key))
                if creator_doc and creator_doc.get("userId"):
                    agent["createdBy"] = creator_doc["userId"]

        # Build pagination envelope
        current_page = page
        per_page = limit
        total_pages = (total_items + per_page - 1) // per_page if per_page > 0 else 0
        has_next = current_page < total_pages
        has_prev = current_page > 1

        # Avoid 404s; return empty list with valid pagination

        return JSONResponse(
            status_code=200,
            content={
                "success": True,
                "agents": agents or [],
                "pagination": {
                    "currentPage": current_page,
                    "limit": per_page,
                    "totalItems": total_items,
                    "totalPages": total_pages,
                    "hasNext": has_next,
                    "hasPrev": has_prev,
                },
            }
        )
    except HTTPException:
        raise
    except Exception as e:
        raise _route_failure(request, e, "load your agents") from e


async def _write_draft(
    request: Request, agent_id: str, body: dict[str, Any], *, keep_gone: bool = True,
) -> tuple[dict[str, Any], dict[str, Any], str, dict[str, Any]]:
    """Writes ``body`` over the agent (the draft) through the agent service: its document, then each of its
    toolsets, knowledge, MCP servers and skills that ``body`` names, each replaced whole. Publishes nothing.
    Answers the services, the caller, the org and the service's answer."""
    services = await get_services(request)
    user_context = _get_user_context(request)
    org_key = current_org_id()

    patch = AgentPatch.model_validate(body)
    actor = await _build_agent_actor(
        user_context, services, is_admin=await _administers_for_a_tool_edit(request, services, patch),
    )
    try:
        result = await _agent_service(
            services, request, hooks=_write_hooks(request, services, body, actor.user_key, keep_gone=keep_gone),
        ).update(actor, agent_id, patch)
    except Exception:
        # The agent's document may already be written when a later step (a toolset, knowledge, MCP
        # server or skill) fails, so the directory still hears of the change, as it did on main.
        try:
            await directory_events(request).agent_changed(org_key, agent_id, get_epoch_timestamp_in_ms())
        except Exception:
            services["logger"].warning("agent.directory_event_failed", exc_info=True)
        raise
    await directory_events(request).agent_changed(org_key, agent_id, get_epoch_timestamp_in_ms())
    await _sync_agent(services, org_key, agent_id)
    return services, user_context, org_key, result


@router.put("/{agent_id}", dependencies=[_AGENT_ID_LOG, Depends(require_scopes(OAuthScopes.AGENT_WRITE))])
async def update_agent(request: Request, agent_id: str) -> JSONResponse:
    """Update an agent using graph-based architecture"""
    try:
        body = _parse_request_body(await request.body())
        services, user_context, org_key, result = await _write_draft(request, agent_id, body)
        logger = services["logger"]
        # A save publishes unless it asks to stay a draft (`"publish": false`): today's builder has no
        # publish step, and its saves must keep reaching chats as they always did.
        if body.get("publish") is False:
            return JSONResponse(
                status_code=200,
                content={**result, "status": "success", "message": "Draft saved", "version": None},
            )
        try:
            published, _ = await _publish_draft(
                request, services, org_key, agent_id, user_context["userId"], body.get("versionNote"),
            )
        except Exception as e:
            # The edit is saved; it stays a draft the editor can publish again from its versions.
            error_class.log_failure(logger, "agent.route.failed", e, op="publish", include_error_text=False)
            return JSONResponse(
                status_code=200,
                content={
                    **result,
                    "status": "partial_success",
                    "message": "Agent saved, but publishing it failed. Publish it again from its versions.",
                    "version": None,
                },
            )
        return JSONResponse(
            status_code=200,
            content={**result, "version": published.summary()},
        )
    except HTTPException:
        raise
    except Exception as e:
        raise _route_failure(request, e, "save this agent", writes_body=True) from e


@router.get("/{agent_id}/internal/deletion")
async def get_agent_deletion_internal(
    agent_id: str,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
    claims: Mapping[str, Any] = Depends(require_service_token(TokenScopes.AGENT_ERASE)),
) -> dict[str, str]:
    """Whether the agent's delete committed, for Node's agent-erasure sweeper (H5): ``deleted``, ``live`` or ``absent``.

    Node signs the org into the service token; an agent outside it reads as absent. A graph failure is a 503, never an
    answer: Node erases an agent's memories only on ``deleted``.
    """
    org_id = (bound_org_id() or "").strip()
    if not org_id:
        raise HTTPException(status_code=400, detail="Service token must carry orgId")
    try:
        state = await agent_deletion_state(graph_provider, agent_id, org_id)
    except Exception as e:
        _log.warning("agent_deletion.lookup_failed errorType=%s", type(e).__name__)
        raise HTTPException(status_code=503, detail="The agent's state could not be read") from e
    return {"state": state.value}


class AgentNamesRequest(BaseModel):
    agent_keys: list[str] = Field(alias="agentKeys", max_length=MAX_AGENT_KEYS)
    # Absent from a Node older than ADR-UI-03, which reads only ``names``.
    include: list[Literal["latestVersion"]] = Field(default_factory=list, max_length=1)


@router.post("/internal/names")
async def get_agent_names_internal(
    body: AgentNamesRequest,
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
    claims: Mapping[str, Any] = Depends(require_service_token(TokenScopes.AGENT_NAMES)),
) -> dict[str, dict[str, Any]]:
    """The names of the token's org's agents by key, for Node's usage report, budget notices and admin lists (WP-51,
    ADR-UI-03); with ``include: ["latestVersion"]`` also ``latestVersions``, each named agent's latest published
    version (a key with none yet is absent).

    Node signs the org into the service token; a key outside it is absent from the answer, as an unknown one is. A
    graph failure is a 503, never a partial answer: Node then shows the agents unnamed.
    """
    org_id = (bound_org_id() or "").strip()
    if not org_id:
        raise HTTPException(status_code=400, detail="Service token must carry orgId")
    try:
        names = await agent_names(graph_provider, body.agent_keys, org_id)
        answer: dict[str, dict[str, Any]] = {"names": names}
        if "latestVersion" in body.include:
            answer["latestVersions"] = await latest_versions(AgentVersionStore(graph_provider), list(names), org_id)
    except Exception as e:
        _log.warning("agent_names.lookup_failed errorType=%s", type(e).__name__)
        raise HTTPException(status_code=503, detail="The agents' names could not be read") from e
    return answer


async def _shared_with(graph_provider: IGraphDBProvider, agent_id: str, logger: Logger) -> dict[str, list[str]]:
    """The users (by user id) and teams an agent is shared with, read before it is deleted so Node can tell them.
    A failed read tells no one and does not stop the delete."""
    from app.agents.agent_purge import _source

    try:
        edges = await graph_provider.get_edges_to_node(
            f"{CollectionNames.AGENT_INSTANCES.value}/{agent_id}", CollectionNames.PERMISSION.value, raise_on_error=True,
        )
        grantees = [_source(edge) for edge in edges or []]
        users = []
        for coll, key in grantees:
            if coll == CollectionNames.USERS.value:
                user = await graph_provider.get_document(key, CollectionNames.USERS.value)
                if isinstance(user, dict) and user.get("userId"):
                    users.append(user["userId"])
    except Exception as e:
        error_class.log_failure(logger, "agent.route.failed", e, op="delete_audience", include_error_text=False)
        return {}
    return {"notifyUsers": users, "notifyTeams": [key for coll, key in grantees if coll == CollectionNames.TEAMS.value]}


@router.delete("/{agent_id}", dependencies=[_AGENT_ID_LOG, Depends(require_scopes(OAuthScopes.AGENT_WRITE))])
async def delete_agent(request: Request, agent_id: str) -> JSONResponse:
    """Soft-delete an agent (tombstone) using a transaction to ensure atomicity."""
    txn_id = None
    services = None
    try:
        services = await get_services(request)
        user_context = _get_user_context(request)
        org_key = user_context["orgId"]

        user_doc = await _get_user_document(user_context["userId"], services["graph_provider"], services["logger"])

        perm = await check_agent_permission_or_503(services["graph_provider"], agent_id, user_doc["_key"], org_key)
        if not perm:
            raise AgentNotFoundError(agent_id)

        if not perm.get("can_delete", False):
            raise PermissionDeniedError("delete this agent (only owner can delete)")

        agent = await get_agent_or_503(services["graph_provider"], agent_id, org_key)
        if not agent:
            raise AgentNotFoundError(agent_id)

        agent.update(perm)
        audience = await _shared_with(services["graph_provider"], agent_id, services["logger"])

        # Begin transaction for atomic deletion
        txn_id = await services["graph_provider"].begin_transaction(
            read=[
                CollectionNames.AGENT_INSTANCES.value,
                CollectionNames.AGENT_TOOLSETS.value,
                CollectionNames.AGENT_TOOLS.value,
                CollectionNames.AGENT_KNOWLEDGE.value,
            ],
            write=[
                CollectionNames.AGENT_INSTANCES.value,
                CollectionNames.AGENT_TOOLSETS.value,
                CollectionNames.AGENT_TOOLS.value,
                CollectionNames.AGENT_KNOWLEDGE.value,
                CollectionNames.AGENT_HAS_TOOLSET.value,
                CollectionNames.AGENT_HAS_KNOWLEDGE.value,
                CollectionNames.TOOLSET_HAS_TOOL.value,
                CollectionNames.PERMISSION.value,
                *LOCK_COLLECTIONS,
            ],
        )

        # Soft-delete: marks the agent instance deleted; related toolsets/tools/knowledge remain.
        result = await services["graph_provider"].delete_agent(
            agent_id, user_doc["_key"], org_key, transaction=txn_id
        )
        if not result:
            raise HTTPException(status_code=500, detail="Failed to delete agent")  # the handler below rolls back

        # Commit transaction on success
        await services["graph_provider"].commit_transaction(txn_id)
        txn_id = None
        await _sync_agent(services, org_key, agent_id)
        await directory_events(request).agent_changed(org_key, agent_id, None)

        # A service-account agent's own sign-ins go at once; the graph is purged after the grace window.
        revoked = {"toolsetCredentials": 0, "mcpCredentials": 0, "apiToolsetCredentials": 0}
        if agent.get("isServiceAccount"):
            revoked = await revoke_agent_credentials(
                services["config_service"], org_key, agent_id, services["logger"], event="agent.route.failed",
            )

        return JSONResponse(
            status_code=200,
            content={
                "status": "success",
                "message": "Agent deleted successfully",
                **audience,
                "name": agent.get("name"),
                "deleted": {
                    "agents": 1,
                    "toolsets": 0,
                    "tools": 0,
                    "knowledge": 0,
                    "edges": 0,
                    **{k: v for k, v in revoked.items() if v is not None},
                },
            },
        )
    except Exception as e:
        if txn_id is not None and services is not None:
            try:
                await services["graph_provider"].rollback_transaction(txn_id)
            except Exception as rb_err:
                _rollback_failed(services["logger"], rb_err)
        if isinstance(e, HTTPException):
            raise
        raise _route_failure(request, e, "delete this agent") from e


# ============================================================================
# Agent Chat Endpoints
# ============================================================================

UNIVERSAL_AGENT_ID = "agentIdPlaceholder"


@router.get(
    "/{agent_id}/readiness",
    response_model=AgentReadiness,
    response_model_by_alias=True,
    dependencies=[
        Depends(
            require_scopes(
                OAuthScopes.AGENT_EXECUTE,
                service_scopes=(TokenScopes.CONVERSATION_CREATE,),
            )
        )
    ],
)
async def get_agent_readiness(request: Request, agent_id: str) -> AgentReadiness:
    """Which of this agent's toolsets and MCP servers the caller can use, and whether a run would start."""
    try:
        services = await get_services(request)
        user_context = _get_user_context(request)
        org_key = current_org_id()
        graph_provider = services["graph_provider"]

        agent = await get_agent_or_503(graph_provider, agent_id, org_key)
        if not agent:
            raise AgentNotFoundError(agent_id)
        # As in the run: every agent, a service-account agent included, answers to the caller's own
        # permission on it; a service-account agent that keeps its own access uses the credentials kept for it.
        await _assert_agent_belongs_to_caller_org(agent, graph_provider, org_key, agent_id)
        user_doc = await _get_user_document(user_context["userId"], graph_provider, services["logger"])
        if not await check_agent_permission_or_503(graph_provider, agent_id, user_doc["_key"], org_key):
            raise AgentNotFoundError(agent_id)
        own_access = (
            bool(agent.get("isServiceAccount", False))
            and get_agent_caller_policy().service_agents_keep_their_own_access()
        )

        config_service = services["config_service"]
        from app.agents.mcp.service import is_mcp_enabled
        from app.services.featureflag.platform_settings import is_actions_enabled

        actions_enabled, mcp_enabled = await asyncio.gather(
            is_actions_enabled(config_service), is_mcp_enabled(config_service),
        )
        mcp_servers = (agent.get("mcpServers") or []) if mcp_enabled else []
        if mcp_servers:
            mcp_servers = await usable_mcp_servers(
                mcp_servers, config_service, org_key, user_context["userId"], agent=agent, agent_id=agent_id,
            )
        return await compute_agent_readiness(
            agent,
            user_context,
            config_service=config_service,
            agent_id=agent_id,
            toolsets=agent.get("toolsets", []) if actions_enabled else [],
            mcp_servers=mcp_servers,
            agent_credentials=own_access,
        )
    except HTTPException:
        raise
    except Exception as e:
        _log.error("get_agent_readiness failed: %s", error_text(e), exc_info=True)
        raise HTTPException(status_code=400, detail=action_failed("check this agent's readiness")) from e


@router.post(
    "/{agent_id}/chat",
    dependencies=[
        Depends(require_scopes(OAuthScopes.AGENT_EXECUTE, OAuthScopes.CONVERSATION_CHAT)),
        Depends(require_agent_execute_for_named_agents),
        Depends(require_identified_caller),
        Depends(guard_agent_route),
    ],
)
async def chat(request: Request, agent_id: str) -> JSONResponse:
    """Chat with an agent (non-streaming).

    Runs the exact agent-loop pipeline `chat_stream()` does by invoking that
    route function and draining its `body_iterator` (see `stream_collector`),
    rather than duplicating its setup: that setup is too security-sensitive
    (credential lookup scoping — see its own comments) to risk drifting.

    Called by Node's `POST /api/v1/agents/:agentKey/conversations` and
    `POST /api/v1/agents/:agentKey/conversations/:id/messages`, which persist
    the returned `completion_data` via `saveCompleteConversation`.
    """
    request.state.chat_streaming = False
    streaming_response = await chat_stream(request, agent_id)
    if not isinstance(streaming_response, StreamingResponse):
        return streaming_response  # pragma: no cover - chat_stream() only returns StreamingResponse today

    outcome = await collect_stream_outcome(
        streaming_response.body_iterator, request.is_disconnected,
        keep_events=get_chat_extension().completion_events(),
    )
    return outcome.to_response()


ToolsetConfigResolution = tuple[dict[str, Any], list[dict[str, Any]], list[str], list[str]]


async def _resolve_toolset_configs(
    config_service: ConfigurationService,
    named_toolsets: list[dict[str, Any]],
    *,
    credential_lookup_id: str,
    executing_user_id: str,
    prefetched: dict[str, dict[str, Any]],
    agent_id: str,
    is_service_account: bool,
    logger: Logger,
    bound: frozenset[str] = frozenset(),
) -> ToolsetConfigResolution:
    """Fetch every toolset's credentials concurrently (SECURITY-CRITICAL: see the
    chat route's "LOAD TOOLSET CONFIGS" block for the credential-owner rules).

    Returns ``(toolset_configs, configured_toolsets, missing_display_names,
    unauthenticated_display_names)``. Shared by the legacy chat route and the
    durable run assembler, so both resolve credentials the same way.

    ``bound``: the instances whose credential the turn's resolution already holds
    ready for ``credential_lookup_id`` (CPD-10); their record is not read here.
    """
    from app.agents.constants.toolset_constants import get_toolset_config_path
    from app.harness.credentials.tool_credentials import toolset_reference
    from app.modules.agents.readiness import TOOLSET_SCOPE_PERSONAL, held_sign_in

    async def _fetch_toolset_config(toolset: dict) -> tuple[dict, Any]:
        """Return (toolset, config_or_None) without raising.

        Uses instanceId (admin-created instance) if available, otherwise falls
        back to the legacy toolset name for backward compatibility.
        For service account agents, uses agentKey as the credential owner.
        """
        instance_id = toolset.get("instanceId")
        toolset_name = toolset.get("name", "")
        lookup_key = instance_id
        if lookup_key in bound:
            return toolset, await held_sign_in(config_service, lookup_key, executing_user_id, agent_owned=is_service_account)
        # `get_assistant_agent` already read this exact etcd path
        # (`/services/toolsets/{instanceId}/{userId}`) for the assistant
        # agent — reuse it rather than issuing the same read per toolset.
        cached = (
            prefetched.get(lookup_key)
            if credential_lookup_id == executing_user_id
            else None
        )
        if cached is not None:
            return toolset, cached
        try:
            etcd_path = get_toolset_config_path(lookup_key, credential_lookup_id)
            config = await config_service.get_config(etcd_path)
            return toolset, config
        except SecretUnavailable:
            raise
        except Exception as exc:
            logger.warning(f"Failed to load config for toolset '{toolset_name}' (lookup_key='{lookup_key}'): {error_text(exc)}")
            return toolset, None

    # Fetch ALL toolset configs in parallel
    fetch_results = await asyncio.gather(*[_fetch_toolset_config(t) for t in named_toolsets])

    toolset_configs: dict[str, Any] = {}  # references to credentials, never their values
    configured_toolsets = []
    missing_toolset_display_names: list[str] = []        # no config found at all
    unauthenticated_toolset_display_names: list[str] = []  # config exists but OAuth not completed

    for toolset, config in fetch_results:
        instance_id = toolset.get("instanceId")
        toolset_name = toolset.get("name", "")
        lookup_key = instance_id
        display_name = toolset.get("instanceName") or toolset.get("displayName") or toolset_name.replace("_", " ").title()

        if config and config.get("isAuthenticated", False):
            # Fully configured and authenticated — allow
            # Use instanceId as the toolset_configs key so downstream code
            # (_build_tool_to_toolset_map) can look it up correctly.
            # A reference only: the record is resolved by handle when a client is created (P2.4a).
            toolset_configs[lookup_key] = toolset_reference(
                lookup_key, credential_lookup_id, personal=config.get("scope") == TOOLSET_SCOPE_PERSONAL,
            )
            configured_toolsets.append(toolset)
        elif config:
            # Config saved but authentication not completed (e.g. OAuth flow pending)
            unauthenticated_toolset_display_names.append(display_name)
            cred_owner = f"agent '{agent_id}'" if is_service_account else f"user '{executing_user_id}'"
            logger.warning(
                f"Toolset '{toolset_name}' (instance='{instance_id}') is configured but not "
                f"authenticated for {cred_owner}. Auth flow needs to be completed."
            )
        else:
            # No config found at all
            missing_toolset_display_names.append(display_name)
            cred_owner = f"agent '{agent_id}'" if is_service_account else f"user '{executing_user_id}'"
            logger.warning(
                f"Toolset config not found for {cred_owner} / "
                f"toolset '{toolset_name}' (instance='{instance_id}'). "
                "Credentials need to be configured."
            )

    return (
        toolset_configs,
        configured_toolsets,
        missing_toolset_display_names,
        unauthenticated_toolset_display_names,
    )


async def usable_mcp_servers(
    servers: list[dict[str, Any]],
    config_service: ConfigurationService,
    org_id: str,
    user_id: str,
    *,
    agent: dict[str, Any],
    agent_id: str,
) -> list[dict[str, Any]]:
    """An agent's attached MCP servers without those the edition says may not be used when ``user_id`` runs it: the
    agent runs as if they were never attached, so they are never reported or waited on."""
    from app.edition_config import unusable_agent_mcp_server_ids

    unusable = await unusable_agent_mcp_server_ids(
        servers, config_service, org_id, user_id, agent={**agent, "_key": agent_id},
    )
    return [server for server in servers if server.get("instanceId") not in unusable]


async def _resolve_mcp_server_configs(
    config_service: ConfigurationService,
    named_mcp_servers: list[dict[str, Any]],
    *,
    org_id: str,
    credential_lookup_id: str,
    executing_user_id: str,
    agent_id: str,
    is_service_account: bool,
    logger: Logger,
    bound: frozenset[str] = frozenset(),
    prefetched: dict[str, dict[str, Any]] | None = None,
    blocked: list[dict[str, Any]] | None = None,
) -> ToolsetConfigResolution:
    """Resolve every attached MCP server's instance and effective auth concurrently
    (SECURITY-CRITICAL: see the chat route's "LOAD MCP SERVER CONFIGS" block).

    Returns ``(mcp_server_configs, configured_mcp_servers, missing_display_names,
    unauthenticated_display_names)``. Shared with the durable run assembler.

    ``bound``: as in ``_resolve_toolset_configs``; the instance definition is still
    read (it holds the transport), the credential record is not. ``prefetched``: instances and
    auth the assistant's listing already read. ``blocked``, when given, receives each missing or
    unconnected server, for the chat to offer a Connect button per server.
    """
    from app.agents.mcp import service as mcp_service
    from app.agents.mcp.instance_scope import get_instance_for_org
    from app.harness.credentials.tool_credentials import REF_KEY, mcp_reference

    async def _fetch_mcp_server_config(
        mcp_server: dict,
    ) -> tuple[dict, dict[str, Any] | None, dict[str, Any] | None]:
        """Return (mcp_server, instance_or_None, effective_auth) without raising."""
        instance_id = mcp_server["instanceId"]
        if prefetched_entry := (prefetched or {}).get(instance_id):
            instance = prefetched_entry["instance"]
            return mcp_server, instance, {} if instance_id in bound else prefetched_entry["auth"]
        try:
            # A service account's agent never reaches a user's personal server.
            instance = await get_instance_for_org(
                instance_id, config_service, org_id, None if is_service_account else executing_user_id,
            )
            if not instance:
                return mcp_server, None, None
            if instance_id in bound:
                return mcp_server, instance, {}
            effective_auth = await mcp_service.resolve_effective_user_auth(
                instance, credential_lookup_id, config_service,
            )
            return mcp_server, instance, effective_auth
        except Exception as exc:
            logger.warning(f"Failed to load MCP server config for instance '{instance_id}': {error_text(exc)}")
            return mcp_server, None, None

    mcp_fetch_results = await asyncio.gather(*[_fetch_mcp_server_config(m) for m in named_mcp_servers])

    mcp_server_configs: dict[str, dict[str, Any]] = {}  # instance metadata and credential references
    configured_mcp_servers = []
    missing_mcp_server_display_names: list[str] = []          # instance no longer exists
    unauthenticated_mcp_server_display_names: list[str] = []  # instance exists, auth incomplete

    for mcp_server, instance, effective_auth in mcp_fetch_results:
        instance_id = mcp_server["instanceId"]
        display_name = mcp_server.get("displayName") or mcp_server.get("name") or instance_id

        if instance is None:
            missing_mcp_server_display_names.append(display_name)
            if blocked is not None:
                blocked.append({"instanceId": instance_id, "name": display_name, "problem": "not_found"})
            logger.warning(f"MCP server instance '{instance_id}' not found for agent {agent_id}.")
            continue

        if mcp_service.is_effective_auth_authenticated(effective_auth):
            # The auth record is resolved by handle when the session opens (P2.4a).
            mcp_server_configs[instance_id] = {
                "instance": instance,
                REF_KEY: mcp_reference(instance_id, credential_lookup_id),
                "ownerId": credential_lookup_id,
            }
            configured_mcp_servers.append(mcp_server)
        else:
            unauthenticated_mcp_server_display_names.append(display_name)
            if blocked is not None:
                blocked.append({
                    "instanceId": instance_id,
                    "name": display_name,
                    "problem": "not_connected",
                    "authMode": instance.get("authMode"),
                    "sharedCredential": mcp_service.uses_shared_credential(instance),
                })
            cred_owner = f"agent '{agent_id}'" if is_service_account else f"user '{executing_user_id}'"
            logger.warning(
                f"MCP server '{display_name}' (instance='{instance_id}') is not authenticated "
                f"for {cred_owner}."
            )

    return (
        mcp_server_configs,
        configured_mcp_servers,
        missing_mcp_server_display_names,
        unauthenticated_mcp_server_display_names,
    )


def refuse_agents_off_by_mode(profile: ChatProfile, agent_id: str) -> None:
    """400 ``AI_MODE_AGENTS_OFF`` for a built agent's turn in an AI mode that turns agents off. The assistant
    (``agentIdPlaceholder``) is not refused: `assistant_as_quick_search` serves it. A 400 whose ``detail.code`` names
    the refusal is what Node relays to the web app, the REST API and MCP clients as that code (``ai-stream.ts``
    ``refusalFrom``); a 403 reached them as ``internal_error``."""
    if agent_id != UNIVERSAL_AGENT_ID and not profile.built_agents:
        raise HTTPException(status_code=400, detail={"code": AGENTS_OFF_CODE, "message": AGENTS_OFF_MESSAGE})


def assistant_as_quick_search(
    request: Request,
    body: dict[str, Any],
    resolved: Any,  # noqa: ANN401 - the turn Node resolved, or None
    *,
    retrieval_service: Any,  # noqa: ANN401
    graph_provider: Any,  # noqa: ANN401
    config_service: ConfigurationService,
    cancellation_registry: Any,  # noqa: ANN401
) -> StreamingResponse:
    """The assistant's agent-mode turn (the web chat's agent mode, the OpenAI-compatible API) as the quick search
    `/chat/stream` runs, for an AI mode that serves agent chat that way."""
    from app.api.routes.chatbot import ChatQuery as AssistantQuery
    from app.api.routes.chatbot import _generate_chat_stream_via_agent_loop

    # An agent-mode turn: the chat route runs it as a quick search (`private_mode_policy`), keeping the caller's
    # capabilities and the workspace's agent instructions.
    query = get_chat_extension().chat_query_model(AssistantQuery)(**{**body, "chatMode": "agent"})
    stream = with_resolved_stages(resolved, _generate_chat_stream_via_agent_loop(
        request=request, query_info=query, retrieval_service=retrieval_service, graph_provider=graph_provider,
        config_service=config_service, cancellation_registry=cancellation_registry, resolved=resolved,
    ))
    return StreamingResponse(stream, media_type="text/event-stream", headers={
        "Cache-Control": "no-cache", "Connection": "keep-alive",
        "Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "Cache-Control",
    })


# Node opens this stream with no bound of its own (executeStream; undici's ~300 s header timeout), after it has already
# sent the browser its SSE head: a hung store answers 503 + Retry-After here, which Node turns into a RUN_ERROR frame.
# PostgreSQL adds ABORT_TIMEOUT_S (5 s) for the rollback.
# shortcut: a copy of code_graph's deadline guard with no env knob; fold into a shared deadline helper once one exists.
_CHAT_STREAM_PRE_S = 8.0


@router.post(
    "/{agent_id}/chat/stream",
    dependencies=[
        Depends(
            require_scopes(OAuthScopes.AGENT_EXECUTE, OAuthScopes.CONVERSATION_CHAT)
        ),
        Depends(require_agent_execute_for_named_agents),
        Depends(require_identified_caller),
        Depends(guard_agent_route),
    ],
)
async def chat_stream(request: Request, agent_id: str) -> StreamingResponse:
    """Chat with an agent using streaming response"""
    # Bounds only the reads before the first byte: the handler returns the StreamingResponse, whose body (the model
    # turn) runs after this block has exited, with no bound and no store deadline.
    guard = asyncio.timeout(_CHAT_STREAM_PRE_S)
    try:
        # The store's own limit ends a second after the guard, so the guard (a 503) answers, not a store-side error.
        with store_deadline(time.monotonic() + _CHAT_STREAM_PRE_S + 1.0):
            async with guard:
                return await _chat_stream(request, agent_id)
    except TimeoutError as exc:
        if not guard.expired():
            raise  # a step's own timeout, not this bound
        error_class.log_failure(request.app.container.logger(), "agent.chat_stream_deadline_exceeded", exc,
                                include_error_text=False, level=logging.WARNING, deadline_s=_CHAT_STREAM_PRE_S)
        raise HTTPException(status_code=HttpStatusCode.SERVICE_UNAVAILABLE.value, detail=DATABASE_UNREACHABLE,
                            headers={"Retry-After": "5"}) from None


async def _chat_stream(request: Request, agent_id: str) -> StreamingResponse:
    timer = StageTimer()
    resolved = None
    try:
        services = await get_services(request)
        logger = services["logger"]

        config_service = services["config_service"]
        graph_provider = services["graph_provider"]
        retrieval_service = services["retrieval_service"]
        reranker_service = None  # reranking is not wired; the slot is kept for call signatures
        config_service = services["config_service"]
        user_context = _get_user_context(request)
        refuse_unidentified_caller(user_context)
        org_key = user_context["orgId"]
        body = _parse_request_body(await request.body())
        try:
            chat_query = get_chat_extension().chat_query_model(ChatQuery)(**body)
        except ValidationError as exc:
            # Say what is wrong (e.g. the unknown filter key and the allowed ones).
            raise HTTPException(
                status_code=400,
                detail="; ".join(e["msg"].removeprefix("Value error, ") for e in exc.errors()),
            ) from exc
        # Before anything is read: a header that does not verify is refused, never served from the reads below.
        resolved = await resolved_turn_or_401(
            request, agent_id=agent_id, conversation_id=chat_query.conversationId,
        )
        bind_resolved_stages(resolved)
        mode_profile = await chat_profile(config_service, org_key, chat_query.modelKey)
        refuse_agents_off_by_mode(mode_profile, agent_id)
        # Optional, and resolved here rather than in get_services: it costs a
        # vector-DB round trip, which the list/read/template routes never need.
        entity_vector_store = await load_entity_vector_store(
            request.app.container, logger, org_key,
        )

        timer.mark("services")
        protocol = _resolve_protocol(chat_query, request)
        logger.debug("chat_stream: resolved protocol=%s (body.protocol=%r, query=%r)",
                     protocol, chat_query.protocol, request.query_params.get("protocol"))

        cancellation_registry = await get_run_cancellation_registry(request)
        # A real HTTP 409 is only possible here, before `StreamingResponse`
        # is returned — once `_run()` starts, the response is already
        # committed to 200. See `RunCancellationRegistry.is_active`.
        if chat_query.runId and await cancellation_registry.is_active(chat_query.runId):
            raise HTTPException(
                status_code=409, detail=f"runId '{chat_query.runId}' is already active",
            )
        # The run's measurement frames carry per-call cache counts: only an admin or a service account keeps the flag.
        # Decided here, while a token Node refuses can still be answered 401; the stream below has sent its 200.
        measurement_frames = bool(chat_query.includeRetrievalContext) and await may_receive_measurement_frames(request)
        if agent_id == UNIVERSAL_AGENT_ID and mode_profile.agent_chat_as_quick:
            # The quick turn skips the reads below, and with them this route's live-person check.
            _require_live_person(await get_user_or_503(graph_provider, user_context["userId"]))
            return assistant_as_quick_search(
                request, {**body, "includeRetrievalContext": measurement_frames}, resolved, retrieval_service=retrieval_service, graph_provider=graph_provider,
                config_service=config_service, cancellation_registry=cancellation_registry,
            )

        platform_events.emit(
            "agent.run.started",
            org_id=user_context.get("orgId"),
            user_id=user_context.get("userId"),
            user_email=user_context.get("email"),
            email_domain=user_context.get("domain"),
            has_tools=bool(chat_query.tools),
            streaming=getattr(request.state, "chat_streaming", True),
        )

        # `chat_query.tools` is a FILTER over the agent's configured toolsets
        # (see the `None` "use every configured toolset" branch further
        # below), not a per-turn LLM-context budget — lazy tool disclosure
        # (`lazy_tools_wiring.py`, default ON) means the number of schemas
        # actually bound to the model no longer scales with this list's
        # size. This is now purely a request-size sanity bound, raised well
        # above any real explicit selection so it stops rejecting legitimate
        # "everything selected" requests exploded client-side into one
        # fullName per action (previously 128, which a handful of
        # multi-action toolsets already exceeded — see chat-input.tsx).
        _MAX_TOOLS = 1024
        if chat_query.tools is not None and len(chat_query.tools) > _MAX_TOOLS:
            raise HTTPException(
                status_code=400,
                detail=f"Too many actions: maximum {_MAX_TOOLS} actions are allowed per request.",
            )

        if agent_id == "agentIdPlaceholder":
            # Lazy: `app.api.routes.toolsets` imports back into this module.
            from app.agents.mcp.service import is_mcp_enabled
            from app.services.featureflag.platform_settings import (
                is_actions_enabled,
                is_user_context_enabled,
            )

            toolset_registry = getattr(request.app.state, "toolset_registry", None)
            # One wave: org lookup, the user document, and platform flags
            # are mutually independent. The flags are resolved here and threaded
            # through because they are deliberately uncached live reads (see
            # `is_actions_enabled`) that `get_assistant_agent` and the toolset/
            # MCP blocks below each used to read again.
            org_info, actions_enabled, mcp_enabled, user_doc, user_context_enabled = await asyncio.gather(
                _get_org_info(user_context, graph_provider, logger),
                is_actions_enabled(config_service),
                is_mcp_enabled(config_service),
                _get_user_document(user_context["userId"], graph_provider, logger),
                is_user_context_enabled(config_service),
            )
            _require_live_person(user_doc)
            # A token without `agent:execute` may chat but not act in the user's connected apps, whose write tools
            # are allowed by default (the MCP endpoint sends such a token's turn with `tools: []`).
            if token_lacks_scope(getattr(request.state, "user", None), OAuthScopes.AGENT_EXECUTE):
                actions_enabled = mcp_enabled = False
            # Built inside the stream below: this is the expensive half of the
            # request (toolset + MCP + knowledge fan-out) and nothing above it
            # needs the result, so it must not delay the response headers.
            agent = None
            prefetched_toolset_auth: dict[str, dict[str, Any]] = {}
            # SENSITIVE: the assistant's MCP instances and credentials, read once.
            prefetched_mcp: dict[str, dict[str, Any]] = {}
            enriched_user_info = await _enrich_user_info(user_context, user_doc)
            _apply_user_context_gate(enriched_user_info, enabled=user_context_enabled)
            perm = {"can_edit": False, "can_share": False, "role": "viewer"}
            knowledge_user_id = user_context["userId"]
            own_access = False

        else:
            actions_enabled = mcp_enabled = None
            prefetched_toolset_auth: dict[str, dict[str, Any]] = {}
            prefetched_mcp: dict[str, dict[str, Any]] = {}
            org_info, agent = await asyncio.gather(
                _get_org_info(user_context, graph_provider, logger),
                get_agent_or_503(services["graph_provider"], agent_id, org_key),
            )
            if not agent:
                raise AgentNotFoundError(agent_id)
            # Every agent runs as the person asking (skills, run ownership,
            # artifacts, audit), whom the agent must be shared with. A
            # service-account agent's actions use the connections stored on
            # the agent, and its knowledge is read as its bound service
            # account, else its creator: see `_service_agent_knowledge_user_id`.
            await _assert_agent_belongs_to_caller_org(agent, graph_provider, org_key, agent_id)
            user_doc = await _get_user_document(user_context["userId"], services["graph_provider"], logger)
            _require_live_person(user_doc)
            enriched_user_info = await _enrich_user_info(user_context, user_doc)
            if resolved is not None and resolved.access_run:
                # Node's agent directory holds a current "may run" for this caller (CPD-10).
                perm = {"can_edit": False, "can_share": False, "role": "viewer"}
            else:
                perm = await check_agent_permission_or_503(services["graph_provider"], agent_id, user_doc["_key"], org_key)
                if not perm:
                    raise AgentNotFoundError(agent_id)
            agent = await agent_for_chat(
                agent, graph_provider, org_key, agent_id, config_service, resolved=resolved is not None,
            )
            # The agent record's own flag, never the request's. Resolved on the definition the turn runs:
            # the binding is versioned, so an unpublished draft's binding must not decide whose knowledge it reads.
            # A service-account agent keeps its own access (tools and knowledge) unless the edition gives every
            # agent the caller's (`AgentCallerPolicy.service_agents_keep_their_own_access`).
            own_access = (
                bool(agent.get("isServiceAccount", False))
                and get_agent_caller_policy().service_agents_keep_their_own_access()
            )
            knowledge_user_id = (
                await _service_agent_knowledge_user_id(agent, graph_provider, logger, org_key)
                if own_access
                else user_context["userId"]
            )
            if stored_agent_gates(agent.get(AGENT_GATES_FIELD)) is not None:
                # WP-31 D: only the agent harness holds a run to the agent's plan approval and checks; this loop
                # would run it without them, so it does not run it at all.
                raise HTTPException(status_code=409, detail=GATED_AGENT_NEEDS_HARNESS)

            _apply_user_context_gate(
                enriched_user_info,
                enabled=bool(agent.get("sendUserContext", True)),
            )

        caller_principal = principal_from_request_user(
            user_context, agent_id=None if agent_id == "agentIdPlaceholder" else agent_id,
        )
        await assert_identity_allowed(
            caller_principal, Workload.AGENT,
            config_service=config_service, container=request.app.container,
        )

        async def _run_unbound() -> AsyncGenerator[str, None]:
            """Everything below the authorization checks. Runs after the
            response headers are already on the wire, so the client sees the
            stream open immediately instead of waiting out the config fan-out.

            Failures in here surface as a terminal SSE error frame rather than
            an HTTP status — the status line is long gone by then. Genuine
            auth/not-found errors are raised before this, in `chat_stream`."""
            nonlocal agent, prefetched_toolset_auth, actions_enabled, mcp_enabled
            try:
                # Node sends every Agent-mode question of the assistant here, not to `/chat/stream`, so the
                # assistant's own answers that need no model (the edition's help card) are given here too.
                if agent_id == UNIVERSAL_AGENT_ID:
                    preflight = await get_chat_extension().preflight(
                        chat_query, graph_provider=graph_provider, config_service=config_service,
                        user_id=user_context.get("userId"), org_id=org_key, logger=logger,
                    )
                    if preflight is not None:
                        async for chunk in preflight:
                            yield chunk
                        return
                caps = _parse_agent_capabilities(chat_query.agentCapabilities)
                if agent is None:
                    # With Actions off the assistant loads no toolset or MCP credentials at all, so a
                    # group the person switched off cannot fail the turn.
                    agent, prefetched_toolset_auth = await get_assistant_agent(
                        user_context["userId"], org_key, config_service, graph_provider,
                        toolset_registry, logger,
                        actions_enabled=actions_enabled if caps.actions else False,
                        mcp_enabled=mcp_enabled if caps.actions else False,
                        user_doc=user_doc,
                        mcp_prefetch=prefetched_mcp if caps.actions else None,
                        api_toolsets=caps.actions and actions_enabled is not False,
                    )
                agent.update(perm)
                timer.mark("authz+agent")

                # Determine model key/name: prefer explicit query params, then agent's first model.
                # If neither is available, model_key/model_name stay None and
                # get_llm_for_chat() below resolves the organization's default LLM.
                model_key = chat_query.modelKey
                model_name = chat_query.modelName
                if not model_key and not model_name:
                    agent_models = agent.get("models", [])
                    if agent_models:
                        first_model = agent_models[0]
                        if isinstance(first_model, str) and "_" in first_model:
                            parts = first_model.split("_", 1)
                            model_key = parts[0]
                            model_name = parts[1] if len(parts) > 1 else None
                        elif isinstance(first_model, str):
                            model_key = first_model
                        elif isinstance(first_model, dict):
                            model_key = first_model.get("modelKey")
                            model_name = first_model.get("modelName")
                    if model_key:
                        logger.info(f"Using agent's first model for LLM: modelKey={model_key}, modelName={model_name}")
                    else:
                        logger.info(
                            f"Agent {agent_id} has no configured models; falling back to organization default LLM"
                        )

                # Get LLM for chat. Explicit per-request effort wins; otherwise fall back
                # to the agent's configured default (if any).
                # In a Private mode, with no effort asked for, the mode's default applies (off on cpu and gpu_small),
                # as on the chat route.
                effective_reasoning_effort = mode_profile.reasoning_effort(
                    chat_query.reasoningEffort or agent.get("defaultReasoningEffort"),
                )
                # Independent of each other, and both sit before the first streamed byte.
                llm_result, system_prompts_config = await asyncio.gather(
                    get_llm_for_chat(
                        services["config_service"],
                        model_key,
                        model_name,
                        chat_query.chatMode,
                        reasoning_effort=effective_reasoning_effort,
                    ),
                    load_system_prompts(services["config_service"], logger),
                )
                timer.mark("llm_init")

                if not llm_result:
                    # Its own error code (`llm_not_configured`), as `/chat/stream` says it: no chat model is a
                    # setup the admin must make, not a failed request.
                    raise LLMNotConfiguredError(LLM_MISSING_FOR_CHAT)

                llm = llm_result[0]
                llm_config = llm_result[1]
                is_multimodal_llm = llm_config.get("isMultimodal", False)
                # The mode was budgeted for the requested model; the agent may run another (its own, or one named).
                run_profile = mode_profile
                run_model_key = llm_config.get("modelKey") or model_key
                if run_model_key != chat_query.modelKey:
                    run_profile = await budget_for_model(mode_profile, services["config_service"], run_model_key)

                # Get and filter toolsets — gated on the `ENABLE_ACTIONS` platform flag:
                # when disabled, this is forced empty so `PipesHubToolLoader` (which only
                # loads an external toolset when it appears in `context.agent_toolsets`)
                # loads none of them, regardless of what's attached.
                if actions_enabled is None:
                    from app.services.featureflag.platform_settings import (
                        is_actions_enabled,
                    )

                    actions_enabled = await is_actions_enabled(config_service)
                if mcp_enabled is None:
                    from app.agents.mcp.service import is_mcp_enabled

                    mcp_enabled = await is_mcp_enabled(config_service)
                # The org's flags, this turn's Actions switch and its `tools` selection, in that
                # order; the loaders below only see what passes all three.
                agent_toolsets, agent_mcp_servers, turn_api_toolset_tools = _turn_tool_attachments(
                    agent, caps, actions_enabled=actions_enabled, mcp_enabled=mcp_enabled, tools=chat_query.tools,
                )

                # ============================================================================
                # LOAD TOOLSET CONFIGS (SECURITY-CRITICAL)
                # ============================================================================
                # For normal agents: load toolset configs using the EXECUTING user's ID.
                # This ensures that when a shared agent is executed, the credentials of the
                # user making the request are used, never the agent creator's.
                #
                # For service account agents: load toolset configs using the AGENT KEY.
                # The agent has its own credentials stored at /services/toolsets/{instanceId}/{agentKey},
                # set by someone who can edit the agent, and shared by everyone who may use it.
                #
                # SECURITY MODEL:
                # 1. Toolset nodes in graph DB contain ONLY: instanceId, name, displayName, tools
                # 2. NO userId is stored in toolset nodes (prevents credential leakage)
                # 3. User credentials: /services/toolsets/{instanceId}/{userId}
                # 4. Agent credentials: /services/toolsets/{instanceId}/{agentKey}
                # 5. The lookup key comes from the authenticated request context or the agent record
                # ============================================================================

                # The agent record's own flag, never the request's.
                service_agent = bool(agent.get("isServiceAccount", False))
                executing_user_id = user_context["userId"]
                credential_lookup_id = agent_id if own_access else executing_user_id

                readiness = await compute_agent_readiness(
                    agent,
                    user_context,
                    config_service=config_service,
                    agent_id=agent_id,
                    toolsets=agent_toolsets,
                    prefetched_auth=prefetched_toolset_auth,
                    mcp_servers=agent_mcp_servers,
                    prefetched_mcp=prefetched_mcp,
                    # Credentials the turn's resolution already holds are not read again: the caller's, or the
                    # agent's for a service-account agent that keeps its own access.
                    bound=bound_installations(resolved, credential_lookup_id, service_account=own_access),
                    agent_credentials=own_access,
                    stubs=get_chat_extension().offers_unconnected_tools(chat_query),
                )
                toolset_configs = readiness.toolset_configs  # references to the caller's credentials
                # MCP instances and references to the caller's credentials. An MCP server's instance
                # (transport/url/authMode) is never stored on the graph node.
                mcp_server_configs: dict[str, dict[str, Any]] = readiness.mcp_server_configs

                # The run stops while one of the agent's tools cannot be used, as on main, unless it
                # offers stubs (a group chat's) and the agent is no service agent: then it runs with
                # what the caller has connected, and the model sees the rest as stubs.
                if not readiness.can_send:
                    log_turn_end(
                        logger, "error", error_class="bad_request", code=readiness.blocked_code,
                        run_id=chat_query.runId, duration_ms=round(timer.total_ms), kind="agent", user=user_context,
                        missing=sum(1 for i in readiness.unavailable_tools if i.problem != "not_authenticated"),
                        unauthenticated=sum(1 for i in readiness.unavailable_tools if i.problem == "not_authenticated"),
                    )
                    yield _stream_error_frame(
                        protocol, readiness.blocked_message, code=readiness.blocked_code,
                        details=readiness.blocked_details(agent_id),
                    )
                    return

                if readiness.configured_toolsets is not None:
                    agent_toolsets = readiness.configured_toolsets
                if readiness.configured_mcp_servers is not None:
                    agent_mcp_servers = readiness.configured_mcp_servers
                # The run offers these as stubs (`not_connected_tools`); only an answer that calls one names it.
                unavailable_tools = [item.wire() for item in readiness.unavailable_tools]
                if unavailable_tools:
                    logger.info(
                        f"Agent {agent_id} runs without tools user {executing_user_id!r} has not connected: "
                        f"{[(i['kind'], i['instanceId'], i['problem']) for i in unavailable_tools]}"
                    )

                timer.mark("toolset_cfg")
                timer.mark("mcp_cfg")

                agent_knowledge = agent.get("knowledge", [])
                # The names reach the prompt and the answer: a limited connector a member cannot open is named by its id.
                # Weighed by its limit as it is now: with the org harness on, agent_for_chat served a published version.
                hidden_connector_ids = await hide_limited_names(
                    graph_provider, agent_knowledge, user_context.get("userId", ""), org_key, logger,
                    is_admin=is_request_admin(request),
                )
                # Read here: a policy may answer as another identity than the person asking.
                asking = await get_user_or_503(graph_provider, user_context.get("userId", "")) or {}
                await hide_closed_own_collections(
                    graph_provider, [(agent.get("createdBy"), agent_knowledge)], asking.get("_key") or "", org_key, logger,
                )
                # Anyone the agent is shared with may use a service agent, so it keeps only the sources
                # shared with the org, and a collection (the caller's project collection included) only
                # when it is bound. Both flags are the agent record's own, never the request's.
                collections_allowed = not service_agent or bool(agent.get("serviceAccountUserId"))
                if service_agent:
                    # Without a licence an unbound service agent, which searches as its creator, is held to
                    # the sources everyone can see (its strict scope, set below, keeps an empty one empty).
                    open_sources_only = not collections_allowed and not await _licensed_for_a_run(
                        services["config_service"], logger,
                    )
                    agent_knowledge = await service_account_knowledge(
                        graph_provider, agent_knowledge, knowledge_user_id, org_key, logger,
                        bound=collections_allowed,
                        licensed=not open_sources_only,
                    )
                if chat_query.codeVectorScope == "summary" and not await symbol_units_marked(config_service):
                    log_turn_end(
                        logger, "error", error_class="bad_request", code="code_vector_scope_not_ready",
                        run_id=chat_query.runId, duration_ms=round(timer.total_ms),
                    )
                    yield _stream_error_frame(protocol, SCOPE_NOT_READY_MESSAGE, code="code_vector_scope_not_ready")
                    return
                try:
                    filters = await _resolve_turn_filters(
                        agent_id=agent_id,
                        agent_knowledge=agent_knowledge,
                        requested_filters=chat_query.filters,
                        graph_provider=graph_provider,
                        caller_user_id=user_context.get("userId", ""),
                        org_id=org_key,
                        logger=logger,
                        project_sources=_project_sources(chat_query.allowedFilters),
                        connection_sources=connection_limit(getattr(request.state, "user", None)),
                        retrieval_user_id=knowledge_user_id,
                        searches_knowledge=caps.internal_search,
                        admit_project_collections=collections_allowed,
                        strict=chat_query.strictScope,
                    )
                except (SelectionTooLargeError, SelectionNotReadyError) as exc:
                    code, message = selection_error(
                        exc,
                        agent_limit=agent_id != "agentIdPlaceholder" and not has_selection(chat_query.filters),
                    )
                    log_turn_end(
                        logger, "error", error_class="bad_request", code=code,
                        run_id=chat_query.runId, duration_ms=round(timer.total_ms), kind="agent", user=user_context,
                    )
                    yield _stream_error_frame(protocol, message, code=code)
                    return

                # Apply NO_KB sentinel BEFORE filtering agent_knowledge. When kb is
                # explicitly [] (user deselected all KB sources at runtime), the sentinel
                # ensures filters["kb"] is non-empty so downstream code can distinguish
                # "nothing selected" from "key absent" without needing this function's
                # "keys present but empty → return []" semantics to propagate further.
                if not filters.get("kb") and agent_id != "agentIdPlaceholder":
                    filters["kb"] = [NO_KB_SELECTED_FILTER]

                # A project-scoped chat sets this so an empty effective
                # apps/kb selection stays empty at retrieval time instead of
                # `get_accessible_virtual_record_ids` falling back to
                # "search everything the user can access". A service-account
                # agent needs the same: anyone in the org runs it as one
                # identity, so with no source left it must read nothing, not
                # everything that identity can read.
                if chat_query.strictScope or service_agent:
                    filters["strictScope"] = True

                agent_knowledge = _filter_knowledge_by_enabled_sources(agent_knowledge, filters)
                try:
                    # The universal agent's knowledge is every source the user
                    # reads, and the prompt names each one with its id. A turn
                    # without internal search drops its knowledge below, so a
                    # limit too large to check must not fail it.
                    agent_knowledge = await _knowledge_within_connection(
                        graph_provider,
                        knowledge_user_id,
                        org_key,
                        agent_knowledge,
                        connection_limit(getattr(request.state, "user", None)) if caps.internal_search else None,
                    )
                except SelectionTooLargeError:
                    log_turn_end(
                        logger, "error", error_class="bad_request", code="selection_too_large",
                        run_id=chat_query.runId, duration_ms=round(timer.total_ms), kind="agent", user=user_context,
                    )
                    yield _stream_error_frame(
                        protocol, CONNECTION_LIMIT_TOO_LARGE_MESSAGE, code="selection_too_large",
                    )
                    return
                if chat_query.strictScope and caps.internal_search:
                    agent_knowledge = [
                        *agent_knowledge,
                        *await project_files_knowledge(
                            graph_provider,
                            kb_ids=filters.get("kb") or [],
                            known_ids=[
                                k.get("connectorId") for k in agent_knowledge if isinstance(k, dict)
                            ],
                            logger=logger,
                        ),
                    ]

                # A connector hidden above gets no config: its sync filters' labels (projects, folders, channels)
                # would name it in the prompt. The configs only describe a source; they never set what is searched.
                _stream_conn_ids = [
                    k["connectorId"] for k in agent_knowledge
                    if isinstance(k, dict) and k.get("connectorId") and k["connectorId"] not in hidden_connector_ids
                ]
                web_search_provider = _parse_web_search(agent.get("webSearch"))
                if web_search_provider:
                    web_search_coro = resolve_web_search(
                        config_service, logger, provider=web_search_provider,
                    )
                elif agent_id == "agentIdPlaceholder":
                    web_search_coro = resolve_web_search(config_service, logger)
                else:
                    web_search_coro = None

                # Overlapped: the connector-config fan-out and the web-search lookup
                # touch different keys and neither feeds the other.
                connector_task = asyncio.ensure_future(
                    fetch_connector_configs(config_service, _stream_conn_ids)
                )
                web_search_tool_config = await web_search_coro if web_search_coro is not None else None
                connector_configs = await connector_task
                timer.mark("connector_cfg")
                # Capabilities can only narrow, never expand beyond what the agent is configured with.
                if web_search_tool_config is None:
                    # Off by an admin is not "never set up": the prompt must not tell the user to set it up.
                    web_search_off = (
                        "switched_off"
                        if web_search_coro is not None and await web_search_switched_off(config_service)
                        else "not_configured"
                    )
                elif not _is_web_search_enabled(
                    chat_query.tools, is_universal_agent=agent_id == UNIVERSAL_AGENT_ID,
                ):
                    web_search_off = "tools_filter"
                elif not caps.web_search:
                    web_search_off = "capability_off"
                else:
                    web_search_off = None
                # Only the org default can be unset; an agent with no web search attached is a choice.
                # A turn that switched web search off itself (capability, tools filter) is not asked to set it up.
                web_search_unset = (
                    web_search_off == "not_configured"
                    and web_search_coro is not None
                    and caps.web_search
                    and _is_web_search_enabled(
                        chat_query.tools, is_universal_agent=agent_id == UNIVERSAL_AGENT_ID,
                    )
                )
                if web_search_off:
                    web_search_provider = None
                    web_search_tool_config = None
                # Without this line a turn that silently lost web search looks like any other.
                logger.info(
                    "chat_stream: web search %s (agent_id=%s)",
                    f"off, reason={web_search_off}" if web_search_off
                    else f"on, provider={web_search_tool_config.get('provider')}",
                    agent_id,
                )
                if not caps.internal_search:
                    # The tools that read stored records still load, so a strict scope stays.
                    filters = {
                        "apps": [], "kb": [NO_KB_SELECTED_FILTER],
                        **({"strictScope": True} if filters.get("strictScope") else {}),
                    }
                    agent_knowledge = []

                # Universal Agent Mode (agentIdPlaceholder) is still Chat Assistant —
                # Node routes chatMode=agent here, not through /chat/stream. Inject the
                # org-level Agent custom instructions; real Agent Builder IDs skip this.
                is_placeholder = agent_id == "agentIdPlaceholder"
                custom_instructions = (
                    resolve_custom_instructions(system_prompts_config, resolve_agent_policy(caps))
                    if is_placeholder
                    else None
                )

                extension_fields = get_chat_extension().query_fields(chat_query)
                attachments, previous_conversations = await keep_accessible_attachments(
                    graph_provider,
                    org_id=user_context["orgId"],
                    user_id=user_context["userId"],
                    is_service_account=False,
                    attachments=chat_query.attachments,
                    # The edition may rewrite the history the run reads (shared-chat rows): filter that copy.
                    previous_conversations=extension_fields.pop("previous_conversations", chat_query.previousConversations),
                    logger=logger,
                    connection_sources=connection_limit(getattr(request.state, "user", None)),
                    conversation_id=chat_query.conversationId,
                    acl_version=chat_query.aclVersion,
                )
                # Build query info
                query_info = {
                    "query": chat_query.query,
                    "limit": chat_query.limit,
                    "messages": [],
                    "previous_conversations": previous_conversations,
                    "historyLabel": chat_query.historyLabel,
                    "sourcesGiven": chat_query.sourcesGiven,
                    "thisRunFilesOnly": chat_query.thisRunFilesOnly,
                    "askerSources": chat_query.askerSources,
                    "quickMode": chat_query.quickMode,
                    "chatMode": chat_query.chatMode,
                    "retrievalMode": chat_query.retrievalMode,
                    "filters": filters,
                    "systemPrompt": agent.get("systemPrompt"),
                    "instructions": agent.get("instructions"),
                    "custom_instructions": custom_instructions,
                    # Labs' answer language is for the global agent only; Agent Builder agents keep their own prompt.
                    "response_language": await response_language(config_service) if is_placeholder else None,
                    "projectInstructions": chat_query.projectInstructions,
                    "projectId": chat_query.projectId,
                    "projectToolsSelected": chat_query.strictScope and chat_query.tools is not None,
                    "timezone": chat_query.timezone,
                    "currentTime": chat_query.currentTime,
                    "toolsets": agent_toolsets,
                    "mcpServers": agent_mcp_servers,
                    "mcpServerConfigs": mcp_server_configs,
                    "apiToolsetTools": turn_api_toolset_tools,
                    "knowledge": agent_knowledge,
                    # What the request itself picked: in a turn others read, the only sources a prompt may name.
                    "pickedSourceIds": picked_source_ids(chat_query.filters, filters),
                    # The chat's files it picked: with every member's, the only ones a turn others read is told of.
                    "pickedFileIds": picked_file_ids(chat_query.filters),
                    "skills": _assigned_skill_names(agent),
                    "agentOwnerKey": agent.get("createdBy"),
                    "connector_configs": connector_configs,
                    "toolsetConfigs": toolset_configs,
                    # Attached tools left out of this run (no credentials): the prompt names them.
                    "unavailableTools": unavailable_tools,
                    "conversationId": chat_query.conversationId,
                    # Set only by the trusted in-process durable worker. This
                    # never comes from request JSON and cannot let a public
                    # caller select another run's execution identity.
                    "harnessRunId": getattr(request.state, "harness_run_id", None),
                    "harnessCheckpointStore": getattr(
                        request.state, "harness_checkpoint_store", None
                    ),
                    "harnessVirtualFileSystem": getattr(
                        request.state, "harness_virtual_filesystem", None
                    ),
                    # Stays False for every agent: the run is the caller's (approval cards included).
                    "is_service_account": False,
                    "service_agent": service_agent,
                    "credentialOwner": credential_lookup_id,
                    "knowledgeUserId": knowledge_user_id,
                    "artifact_owner_user_id": None,
                    # The request's authenticated caller, never the identity the agent runs as.
                    "cache_principal_id": cache_principal(user_context, getattr(chat_query, "callerEmail", None)),
                    "isPlaceholderAgent": is_placeholder,
                    "modelName": model_name,
                    "modelKey": model_key,
                    "webSearch": web_search_provider,
                    "webSearchConfig": web_search_tool_config,
                    "webSearchUnset": web_search_unset,
                    "deepResearch": caps.deep_search,
                    "attachments": attachments,
                    "enableRecordIdShortening": chat_query.enableRecordIdShortening,
                    "includeRetrievalContext": measurement_frames,
                    "keywordSearchBudget": chat_query.keywordSearchBudget,
                    TURN_TIME_RANGE_KEY: request_turn_time_range(chat_query),
                    "codeVectorScope": chat_query.codeVectorScope,
                    "runId": chat_query.runId,
                    "resolvedFlowRules": resolved.flow if resolved is not None else None,
                    # Per-tool approvals (`tool_approvals`) and agent sign-ins: the agent, and whether
                    # a card can be answered in this request.
                    "agentKey": None if is_placeholder else agent_id,
                    "isAssistantChat": bool(is_placeholder),
                    "chatStreaming": getattr(request.state, "chat_streaming", True) is not False,
                    "toolApproval": chat_query.toolApproval,
                    "aclVersion": chat_query.aclVersion,
                    "scheduleFiring": scheduled_turn(request.headers),
                    "nodeFeatures": chat_features(request.headers),
                    "nodeAuthorization": request.headers.get("authorization"),
                    "canWriteSkills": not token_lacks_scope(
                        getattr(request.state, "user", None), OAuthScopes.SKILL_WRITE,
                    ),
                }
                query_info.update(extension_fields)

                client_name = request.headers.get("client-name")

                generator = run_agent_loop_stream(
                    query_info,
                    enriched_user_info,
                    llm,
                    logger,
                    retrieval_service,
                    graph_provider,
                    reranker_service,
                    config_service,
                    org_info,
                    model_name=model_name,
                    model_key=model_key,
                    is_multimodal_llm=is_multimodal_llm,
                    client_name=client_name,
                    protocol=protocol,
                    llm_provider=llm_config.get("provider", ""),
                    context_length=llm_config.get("contextLength"),
                    is_reasoning_model=bool(llm_config.get("isReasoning", False)),
                    stage_timer=timer,
                    cancellation_registry=cancellation_registry,
                    entity_vector_store=entity_vector_store,
                    chat_profile=run_profile,
                )

                # Close the bridge with this generator so its producer task is
                # cancelled on disconnect, not whenever the bridge is GC'd.
                async with aclosing(generator):
                    async for _evt in generator:
                        yield _evt
            except SecretUnavailable:
                raise
            except Exception as exc:
                error_code, user_message = classify_exception(exc)
                log_turn_end(
                    logger, "error", exc=exc, code=error_code,
                    run_id=chat_query.runId, duration_ms=round(timer.total_ms), kind="agent", user=user_context,
                )
                yield _stream_error_frame(protocol, user_message, error_code)

        async def _run() -> AsyncGenerator[str, None]:
            # Bound in the task that iterates the stream; see the same wrapper in chatbot.py.
            async with call_scope(
                caller_principal, Workload.AGENT,
                config_service=config_service, container=request.app.container,
                agent_id=None if agent_id == "agentIdPlaceholder" else agent_id,
                conversation_id=chat_query.conversationId,
            ):
                # Closed with this wrapper: a disconnect closes only the outer generator,
                # and the inner one must stop its producer task now, not at GC.
                async with aclosing(_run_unbound()) as inner:
                    async for event in inner:
                        yield event

        return StreamingResponse(
            with_resolved_stages(resolved, _run()),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
    except HTTPException:
        raise
    except Exception as e:
        _log.error(f"Error in chat_stream: {error_text(e)}", exc_info=True)
        # The status the non-streaming route gives the same code: an unexpected failure is ours (500), not the
        # caller's request (400). Every refusal of the request above is an HTTPException and passes through.
        error_code, user_message = classify_exception(e)
        raise HTTPException(status_code=error_status(error_code), detail=user_message) from e
    finally:
        # The stream binds its own task; this one may be reused after the handler returns.
        release_resolved_stages(resolved)
def _stream_error_frame(
    protocol: str, message: str, code: str = "stream_error", details: dict[str, Any] | None = None,
) -> str:
    """Terminal SSE error frame, in whichever protocol the client asked for.

    Used once the response headers are already sent, where an HTTP status is no
    longer available to carry the failure. `details` is what the UI needs to offer
    a fix (for a service-account agent's missing credentials, which tools and what each needs).
    """
    from app.modules.agents.privacy.ledger import with_unopened_provenance

    extra = {"details": details} if details is not None else {}
    if protocol == "agui":
        from app.agents.agent_loop.protocol.agui import AGUIEventType, frame

        evt = frame(AGUIEventType.RUN_ERROR, **with_unopened_provenance({"message": message, "code": code, **extra}))
        return f"event: {evt['event']}\ndata: {json.dumps(evt['data'])}\n\n"
    data = with_unopened_provenance({"message": message, "type": code, **extra})
    return f"event: error\ndata: {json.dumps(data)}\n\n"


def _api_toolset_tools_for_chat(attached: list[str], chat_tools: list[str] | None) -> list[str]:
    """`chat_tools` narrows the attached operations the same way it narrows toolsets; None keeps all."""
    if chat_tools is None:
        return attached
    wanted = set(chat_tools)
    return [ref for ref in attached if ref in wanted]


async def _assistant_api_toolset_tools(
    config_service: ConfigurationService, org_id: str, user_id: str, logger: Logger,
) -> list[str]:
    from app.services.featureflag.platform_settings import is_api_toolsets_enabled

    if not await is_api_toolsets_enabled(config_service):
        return []
    try:
        return await connected_tool_refs(ApiToolsetStore(config_service), org_id, user_id)
    except Exception as e:
        # The assistant still answers without them, like it does without toolsets above.
        logger.error(f"Error fetching API toolsets for the assistant: {error_text(e)}", exc_info=True)
        return []


#: The user may hold no role on a published collection, so the source list does not show its name.
PUBLISHED_COLLECTION_LABEL = "Published collection"
#: Each publication's container is read on its own; a turn does not wait longer than this for all of them.
PUBLISHED_COLLECTIONS_SECONDS = 5.0


async def get_assistant_agent(
    user_id: str,
    org_id: str,
    config_service: ConfigurationService,
    graph_provider: IGraphDBProvider,
    toolset_registry: ToolsetRegistry,
    logger: Logger,
    *,
    actions_enabled: bool | None = None,
    mcp_enabled: bool | None = None,
    user_doc: dict[str, Any] | None = None,
    mcp_prefetch: dict[str, dict[str, Any]] | None = None,
    include_withdrawn_toolsets: bool = False,
    api_toolsets: bool = True,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """
    Get the assistant agent with all authenticated toolsets and accessible connectors.

    Args:
        user_id: User ID
        org_id: Organization ID
        config_service: Configuration service for etcd access
        graph_provider: Graph provider instance
        toolset_registry: Toolset registry instance
        logger: Logger instance
        actions_enabled / mcp_enabled: pre-resolved platform flags. These are
            deliberately uncached reads (see `is_actions_enabled`), so a caller
            that already resolved one passes it in rather than paying for a
            second live read of the same flag in the same request.
        user_doc: the caller's already-fetched user document, if any — avoids
            repeating `get_user_by_user_id` for the same user in one request.
        api_toolsets: False when the chat's Actions switch is off, so no API
            toolset is listed and none of their credentials is read.

    Returns:
        ``(agent, toolset_auth_by_instance_id)``. The second element is the
        credential blob per authenticated toolset instance, handed back so the
        chat handler can skip re-reading the identical etcd paths.
    """
    from app.agents.mcp.instance_scope import list_instances_for_org
    from app.agents.mcp.service import (
        MCPInstancesUnavailable,
        get_authenticated_mcp_servers,
        is_mcp_enabled,
    )
    from app.api.routes.toolsets import get_authenticated_toolsets, is_actions_enabled

    toolset_auth_by_instance: dict[str, dict[str, Any]] = {}

    # Get authenticated toolsets using the helper method — skipped entirely when
    # Actions is disabled (mirrors the MCP gate below): the chat handler forces
    # `agent_toolsets` empty regardless, so this would just be a wasted etcd/graph
    # round-trip on every assistant chat.
    if actions_enabled is None:
        actions_enabled = await is_actions_enabled(config_service)
    if actions_enabled:
        try:
            authenticated_toolsets_list, toolset_auth_by_instance = await get_authenticated_toolsets(
                user_id=user_id,
                org_id=org_id,
                config_service=config_service,
                registry=toolset_registry,
                include_withdrawn=include_withdrawn_toolsets,
            )
        except (SecretUnavailable, ConfigStoreUnavailable):
            raise  # an unreadable or unreachable store must fail the turn, not run it without tools
        except Exception as e:
            error_class.log_failure(logger, "assistant_agent.part_unread", e, part="toolsets", include_error_text=False)
            authenticated_toolsets_list = []
    else:
        authenticated_toolsets_list = []

    # Get authenticated MCP server instances — parallel to toolsets above, no
    # graph attachment required (see `get_authenticated_mcp_servers` docstring).
    # Skipped entirely when MCP is disabled — the chat handler forces
    # `agent_mcp_servers` empty regardless, so this would just be a wasted
    # etcd/graph round-trip on every assistant chat.
    if mcp_enabled is None:
        mcp_enabled = await is_mcp_enabled(config_service)
    if mcp_enabled:
        try:
            mcp_instances = await list_instances_for_org(config_service, org_id, user_id)
            authenticated_mcp_servers_list = await get_authenticated_mcp_servers(
                owner_id=user_id,
                config_service=config_service,
                instances=mcp_instances,
                resolved=mcp_prefetch,
            )
        except (SecretUnavailable, ConfigStoreUnavailable, MCPInstancesUnavailable):
            # An unreadable or unreachable store fails the turn: the org's servers are unknown, not absent (FB-3).
            raise
        except Exception as e:
            error_class.log_failure(logger, "assistant_agent.part_unread", e, part="mcp_servers", include_error_text=False)
            authenticated_mcp_servers_list = []
    else:
        authenticated_mcp_servers_list = []

    # Get all accessible connectors for knowledge sources
    knowledge_sources = []

    try:
        # Get active connector instances accessible to the user
        user = user_doc or await get_caller_user(graph_provider, user_id, org_id=org_id)
        if not user:
            logger.error(f"User not found: {user_id}")
            return {}, toolset_auth_by_instance
        # Same `user_id` the graph expects as in kb_service (User id / document key).
        user_key = user.get("id") or user.get("_key")

        # One knowledge entry per accessible KB record group, matching normal agent shape.
        try:
            page_size = 500
            skip = 0
            while True:
                kbs, total, _ = await graph_provider.list_user_knowledge_bases(
                    user_id=user_key,
                    org_id=org_id,
                    skip=skip,
                    limit=page_size,
                )
                for kb in kbs:
                    kb_id = kb.get("id")
                    if not kb_id:
                        continue
                    title = (kb.get("name") or "").strip() or "Untitled"
                    kn: dict[str, Any] = {
                        "connectorId": kb_id,
                        "name": title,
                        "displayName": title,
                        "type": Connectors.KNOWLEDGE_BASE.value,
                        "filters": {},
                        "filtersParsed": {
                            "records": [],
                        },
                    }
                    knowledge_sources.append(kn)
                if not kbs or skip + len(kbs) >= total:
                    break
                skip += page_size
        except Exception as e:
            error_class.log_failure(logger, "assistant_agent.part_unread", e, part="knowledge_bases", include_error_text=False)

        # The connectors of this org the user passes the gate for, the same list the search's access check uses.
        # Its own try: a failed read lists no connectors and keeps the knowledge bases listed above.
        try:
            connectors = await graph_provider.get_gated_apps(user_key, org_id)
            for connector in connectors:
                connector_id = connector.get("id", "") or connector.get("_key", "")
                connector_name = connector.get("name", "")
                connector_type = connector.get("type", "")

                if connector_type == Connectors.KNOWLEDGE_BASE.value:
                    continue
                # Build knowledge source entry
                knowledge_entry = {
                    "connectorId": connector_id,
                    "name": connector_name,
                    "displayName": connector_name,
                    "type": connector_type,
                    "filtersParsed": {
                        "records": []
                    }
                }
                knowledge_sources.append(knowledge_entry)
        except Exception as e:
            error_class.log_failure(logger, "assistant_agent.part_unread", e, part="connectors", include_error_text=False)

        try:
            listed = {source["connectorId"] for source in knowledge_sources}
            # A search admits a published record only when its source is in the scope. Collections only: the code tools take
            # the assistant's apps as apps the user can open.
            published = await asyncio.wait_for(
                KnowledgePublications(graph_provider, config_service).collections_for(user_id, org_id),
                timeout=PUBLISHED_COLLECTIONS_SECONDS,
            )
            knowledge_sources.extend(
                {
                    "connectorId": collection_id,
                    "name": PUBLISHED_COLLECTION_LABEL,
                    "displayName": PUBLISHED_COLLECTION_LABEL,
                    "type": Connectors.KNOWLEDGE_BASE.value,
                    "filters": {},
                    "filtersParsed": {"records": []},
                }
                for collection_id in published
                if collection_id not in listed
            )
        except Exception as e:
            error_class.log_failure(logger, "assistant_agent.part_unread", e, part="publications", include_error_text=False)
    except Exception as e:
        error_class.log_failure(logger, "assistant_agent.part_unread", e, part="knowledge", include_error_text=False)
        knowledge_sources = []

    # Return assistant agent configuration
    return {
        "systemPrompt": "You are a helpful AI assistant with access to various tools and knowledge sources. Use them to help users accomplish their tasks efficiently.",
        "models": [],
        "startMessage": "Hello! I'm your AI assistant. I have access to your connected tools and knowledge bases. How can I help you today?",
        "name": "assistant",
        "description": "AI assistant with access to all your authenticated tools and knowledge sources",
        "isActive": True,
        "tags": ["assistant", "general-purpose"],
        "toolsets": authenticated_toolsets_list,
        "mcpServers": authenticated_mcp_servers_list,
        # Off when the chat's Actions switch is: the turn reads no API toolset credentials.
        "apiToolsetTools": (
            await _assistant_api_toolset_tools(config_service, org_id, user_id, logger) if api_toolsets else []
        ),
        "knowledge": knowledge_sources,
    }, toolset_auth_by_instance

