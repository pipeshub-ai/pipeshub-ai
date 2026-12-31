from collections.abc import Iterable, Mapping
from logging import Logger
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import BaseMessage
from typing_extensions import TypedDict

from app.config.configuration_service import ConfigurationService
from app.modules.agents.chat_extension import get_chat_extension
from app.modules.agents.context.named_sources import PICKED_SOURCES_KEY
from app.modules.agents.context.told_files import (
    PICKED_FILES_KEY,
    THIS_RUN_FILES_KEY,
)
from app.modules.agents.privacy.ledger import note_shown
from app.modules.code_graph.connectors import agent_knowledge_has_code_connector
from app.modules.retrieval.retrieval_service import RetrievalService
from app.modules.retrieval.turn_filters import (
    TURN_TIME_RANGE_KEY,
    TURN_TIME_RANGE_STATE_KEY,
)
from app.modules.transformers.blob_storage import BlobStorage
from app.services.graph_db.interface.graph_db_provider import (
    SELECTION_FILTER_KEYS,
    IGraphDBProvider,
)
from app.utils.chat_helpers import CitationRefMapper
from app.utils.execute_query import agent_knowledge_has_sql_connector
from app.utils.fetch_slack_thread import agent_knowledge_has_slack_connector
from harness_core.effects.flow import FlowRule

# Default persona when the UI does not supply systemPrompt (keep in sync with API defaults).
DEFAULT_AGENT_SYSTEM_PROMPT = "You are an enterprise questions answering expert"

_DEFAULT_PROMPTS = frozenset({
    DEFAULT_AGENT_SYSTEM_PROMPT,
    "You are a helpful assistant",
    "You are a helpful assistant.",
    "You are a helpful, friendly AI assistant",
    "You are a helpful, friendly AI assistant.",
    "You are a helpful, friendly AI assistant. Respond naturally and concisely.",
    "You are a workplace productivity assistant. Help users with their connected work tools.",
    "You are a workplace productivity assistant. Help users with their connected work tools",
})


def is_custom_agent_system_prompt(system_prompt: str | None) -> bool:
    """True when the workspace supplied a persona distinct from the default placeholder."""
    s = (system_prompt or "").strip()
    return bool(s) and s not in _DEFAULT_PROMPTS


class Document(TypedDict):
    page_content: str
    metadata: dict[str, Any]


class ChatState(TypedDict):
    logger: Logger
    llm: BaseChatModel

    retrieval_service: RetrievalService
    graph_provider: IGraphDBProvider
    reranker_service: object | None  # unused; always None
    config_service: ConfigurationService
    entity_vector_store: Any | None  # EntityVectorStore, optional for graceful degradation

    model_name: str | None
    model_key: str | None

    query: str
    limit: int # Number of chunks to retrieve from the vector database
    messages: list[BaseMessage]  # Changed to BaseMessage for tool calling
    previous_conversations: list[dict[str, str]]
    quick_mode: bool  # Renamed from decompose_query to avoid conflict
    chat_mode: str | None  # "quick", "standard", "analysis", "deep_research", "creative", "precise"
    filters: dict[str, Any] | None
    retrieval_mode: str
    graph_type: str

    # Query analysis results
    query_analysis: dict[str, Any] | None  # Results from query analysis

    # Original query processing (now optional)
    decomposed_queries: list[dict[str, str]]
    rewritten_queries: list[str]
    expanded_queries: list[str]
    web_search_queries: list[str]  # Web search queries for tool calling

    # Search results (conditional)
    search_results: list[Document]
    final_results: list[Document]

    # User and org info
    user_info: dict[str, Any] | None
    org_info: dict[str, Any] | None
    response: str | None
    error: dict[str, Any] | None
    org_id: str
    user_id: str
    # Who owns the artifacts this run makes. The caller, when a service-account
    # agent (running as user_id, its creator) is chatted with by a signed-in user.
    artifact_owner_user_id: str
    # Whose grants knowledge reads (search, record reads, browsing) are checked under: a service-account agent's
    # bound account, else its creator; otherwise user_id. Read it with ``knowledge_user_id_of``.
    knowledge_user_id: str
    # The agent record says it is a service-account agent: its actions use the agent's own connections.
    service_agent: bool
    # Whose provider prompt cache this run may share: the authenticated caller.
    cache_principal_id: str
    user_email: str
    send_user_info: bool
    conversation_id: str | None
    acl_version: int | None
    run_id: str | None

    # Enhanced features
    system_prompt: str | None  # User-defined system prompt
    instructions: str | None  # Agent-specific instructions for the LLM
    custom_instructions: str | None  # Org-level Chat Assistant / Universal Agent Mode instructions
    response_language: str | None  # Labs answer language; global agent only
    project_instructions: str | None  # Author-set instructions from a linked Project (Node ProjectService)
    project_id: str | None  # The project those instructions came from, which the answer's label names
    project_tools_selected: bool  # A project chat whose tools are the ones enabled on the project
    timezone: str | None  # User's timezone (e.g., "America/New_York")
    current_time: str | None  # Current time in user's timezone (ISO 8601)
    admitted_on: str | None  # The UTC day a durable run was admitted; None outside one
    locale: str | None  # G-52: the person's locale (BCP 47), which sets the answer's language
    apps: list[str] | None  # List of app IDs to search in (extracted from knowledge array)
    kb: list[str] | None  # List of KB app IDs to search in (extracted from knowledge array)
    agent_knowledge: list[dict[str, Any]] | None
    picked_source_ids: list[str] | None  # The sources the request picked (`named_sources.picked_source_ids`)
    agent_skills: list[str] | None  # Names of skills explicitly assigned to this agent (AGENT_HAS_SKILL edges) — see AgentContext.agent_skills
    agent_owner_key: str | None  # Graph user key of the agent's owner; assigned skills load only while the owner can see them
    connector_configs: dict[str, Any] | None  # Per-connector sync/indexing filter values from etcd (route pre-fetch)
    has_knowledge: bool  # Whether the agent has real knowledge sources configured (excludes NO_KB_SELECTED sentinel)
    # connector_instances: Deprecated - use toolsets instead
    tools: list[str] | None  # List of tool names to enable for this agent
    web_search_config: dict[str, Any] | None  # Runtime web_search tool config (provider + configuration payload)
    deep_research: bool  # Deep research on: research method in the prompt, more turns, a larger web budget
    web_search_unset: bool  # The org has no web search provider: the prompt tells the model so
    output_file_path: str | None  # Optional file path for saving responses
    tool_to_connector_map: dict[str, str] | None  # Mapping from app_name (tool) to connector instance ID

    # Tool calling specific fields - no ToolExecutor dependency
    pending_tool_calls: bool | None  # Whether the agent has pending tool calls
    tool_results: list[dict[str, Any]] | None  # Results of current tool execution
    tool_records: list[dict[str, Any]] | None  # Full record data from tools (for citation normalization)

    # Toolset-based tool execution (NEW - replaces old connector-based system)
    # SECURITY NOTE: These fields contain sensitive authentication data and should be handled carefully
    tool_to_toolset_map: dict[str, str] | None  # Maps "tool.name" -> instanceId (e.g. "slack.send_message" -> "uuid")
    toolset_configs: dict[str, dict] | None  # SENSITIVE: Auth configs keyed by instanceId (contains credentials)
    agent_toolsets: list[dict] | None  # Toolset metadata from graph (instanceId, name, tools) - NO userId stored

    # MCP server attachment — parallel to the toolset fields above, populated by
    # `agent.py`'s chat handler for both custom agents (graph `mcpServers`) and the
    # assistant/placeholder agent (`get_authenticated_mcp_servers`). Consumed by the
    # agent-loop runtime's `MCPToolProvider`/`MCPAccessResolver` (`app/agents/agent_loop/`).
    mcp_servers: list[dict] | None  # Attached MCP server metadata (instanceId, name, tools) - NO secrets stored
    api_toolset_tools: list[str] | None  # Attached API toolset operations, "<instanceId>:<toolName>"
    mcp_server_configs: dict[str, dict] | None  # SENSITIVE: {instanceId: {"instance": ..., "auth": ..., "ownerId": ...}}
    mcp_tool_load_failures: list[dict] | None  # Runtime discovery failures (soft-skip), populated by MCPToolProvider
    # Attached toolsets/MCP servers the caller has not connected (`readiness.UnavailableTool` wire
    # dicts, no credentials): left out of the run and offered to the model as stubs (`not_connected_tools`).
    unavailable_tools: list[dict[str, Any]] | None

    # Planner-based execution fields
    execution_plan: dict[str, Any] | None  # Planned execution from planner node
    planned_tool_calls: list[dict[str, Any]] | None  # List of planned tool calls to execute
    executed_tool_names: list[str] | None  # Accumulates tool names executed across iterations
    completion_data: dict[str, Any] | None  # Final completion data with citations

    # ⚡ PERFORMANCE: Cache fields (must be in TypedDict to persist between nodes!)
    _cached_agent_tools: list[Any] | None  # Cached list of tool wrappers
    _cached_blocked_tools: dict[str, int] | None  # Cached dict of blocked tools
    _tool_instance_cache: dict[str, Any] | None  # Cached tool instances
    _performance_tracker: Any | None  # Performance tracking object
    _cached_llm_with_tools: Any | None  # ⚡ NUCLEAR: Cached LLM with bound tools (eliminates 1-2s overhead!)

    # Additional tracking fields
    successful_tool_count: int | None  # Count of successful tools
    failed_tool_count: int | None  # Count of failed tools
    tool_retry_count: dict[str, int] | None  # Retry count per tool
    available_tools: list[str] | None  # List of available tool names
    performance_summary: dict[str, Any] | None  # Performance summary data
    all_tool_results: list[dict[str, Any]] | None  # All tool results for the session

    # Enhanced tool result tracking for better LLM context
    tool_execution_summary: dict[str, Any] | None  # Summary of what tools have been executed
    tool_data_available: dict[str, Any] | None  # What data is available from tool executions
    tool_repetition_warnings: list[str] | None  # Warnings about repeated tool calls
    data_sufficiency: dict[str, Any] | None  # Analysis of whether we have sufficient data to answer the query

    # Loop detection and graceful handling
    force_final_response: bool | None  # Flag to force final response instead of tool execution
    loop_detected: bool | None  # Whether a loop was detected
    loop_reason: str | None  # Reason for loop detection
    max_iterations: int | None  # Maximum tool iteration limit

    # Web search specific fields
    web_records: list[dict[str, Any]] | None  # Citation-ready web_search/fetch_url records, accumulated by WebToolAdapter — see app.agents.agent_loop.web_tool_adapter
    web_search_template_context: dict[str, Any] | None  # Template context for web search formatting

    # Pure registry integration - no executor
    available_tools: list[str] | None  # List of all available tools from registry
    tool_configs: dict[str, Any] | None  # Tool configurations (Slack tokens, etc.)
    registry_tool_instances: dict[str, Any] | None  # Cached tool instances

    # True when the request uses a service identity JWT (e.g. Slack bot). Knowledge
    # retrieval still uses the agent creator's userId in state (set in agent routes) for
    # graph ACL; user_info may still carry the real caller's name/email for LLM context.
    is_service_account: bool
    # Whose stored connections the tools use (`{instanceId}/{owner}`): the user, or the
    # service-account agent (SS2: a handle is never issued for anyone else's).
    credential_owner: str | None
    # The Agent Builder agent the turn runs as (its id); None for plain chat and Universal Agent Mode. Today's loop
    # reads that agent's approval rules with it (FG2).
    agent_key: str | None
    # The conversation history's confidentiality label as Node joined it (FG2); None: unknown.
    history_label: dict[str, Any] | None
    # The records the earlier answers sent with the turn used, and whether they are all named; None: unknown.
    sources_given: dict[str, Any] | None
    # The ids of what the asker of an agent named with @ or attached in this question; None: not said.
    asker_sources: list[str] | None
    # The turn's flow rules as Node resolved them (CPD-10, ``X-PipesHub-Resolved``); None: read per request.
    resolved_flow_rules: tuple[FlowRule, ...] | None

    # Placeholder agent flag: when True, knowledge retrieval uses all configured connectors/KBs
    is_placeholder_agent: bool

    # Knowledge retrieval processing fields
    virtual_record_id_to_result: dict[str, dict[str, Any]] | None  # Mapping for citations
    known_record_ids: set[str] | None  # Record IDs the model has been shown — see remember_record_ids()
    known_record_names: dict[str, str] | None  # The same ids with their names, in the order shown (latest last)
    known_node_names: dict[str, str] | None  # Apps, groups and paths shown — see remember_shown_nodes()
    retrieved_by: dict[str, Any] | None  # Which layer found each record — see modules/retrieval/provenance.py
    usage_ledger: Any | None  # Per-request LLM usage — see agents/agent_loop/protocol/run_usage.py
    record_label_to_uuid_map: dict[str, str] | None  # Mapping from R-labels (e.g. "R1") to virtual_record_ids
    qna_message_content: Any | None  # get_message_content() output (list of content items, same as chatbot)
    blob_store: Any | None  # BlobStorage instance for processing results

    is_multimodal_llm: bool | None  # Whether LLM supports multimodal content
    citation_ref_mapper: CitationRefMapper | None  # Bidirectional mapping between tiny refs (ref1, ref2) and full block web URLs
    # TEMPORARY token-savings experiment — see `RecordIdShortener` in
    # `utils/chat_helpers.py`. Opt-in, disabled by default.
    enable_record_id_shortening: bool | None
    # Opt-in measurement surface: when True the stream carries CUSTOM
    # `retrieval_context` and `run_usage` frames. Never on by default.
    include_retrieval_context: bool | None
    # `ChatQuery.keywordSearchBudget`: "short" caps how long a search waits for
    # the keyword (grep) pattern match after its semantic results; None or
    # "full" waits for all of it. See `pattern_match_wait_budget`.
    keyword_search_budget: str | None
    turn_time_range: dict[str, int] | None
    # `ChatQuery.codeVectorScope`: "summary" searches a code file by its record-summary point alone. None or "units": every point.
    code_vector_scope: str | None
    # Set by whatever sets up the request, before any tool runs: when True and the review of a knowledge call's
    # results fails, the call's results are dropped and a notice is shown (`modules/retrieval/retrieved_review`).
    review_strict: bool
    # Set by whatever sets up the request, before any tool runs (`modules/retrieval/chosen_records`): the records chosen
    # earlier in the conversation, and whether they could not be loaded, in which case the answer carries a notice.
    chosen_record_ids: tuple[str, ...]
    chosen_records_unavailable: bool
    # Set when a strict request's review, or its pre-run question check, could not be completed before the answer, so
    # the answer carries the review notice (`modules/retrieval/retrieved_review`).
    review_notice_due: bool
    record_id_shortener: Any | None  # Lazily created by the first knowledge tool call, only when enabled above
    attachments: list[dict[str, Any]] | None  # User-uploaded attachment metadata from the client (recordId, virtualRecordId, mimeType, etc.)
    attachment_record_ids: list[str] | None  # The attachments' virtual record ids the user may read (set by chat modes; also in filters["kb"])
    resolved_attachment_blocks: list | None  # Pre-resolved image_url blocks for multimodal LLM injection; populated on first LLM call

    # Reflection and retry fields (for intelligent error recovery)
    reflection: dict[str, Any] | None  # Reflection analysis result from reflect_node
    reflection_decision: str | None  # Decision: respond_success, respond_error, respond_clarify, retry_with_fix, continue_with_more_tools
    retry_count: int  # Current retry count (starts at 0)
    max_retries: int  # Maximum retries allowed (default 1 for speed)
    is_retry: bool  # Whether this is a retry iteration
    execution_errors: list[dict[str, Any]] | None  # Error details for retry context

    # Multi-step iteration tracking (separate from error retries)
    iteration_count: int  # Current iteration count for multi-step tasks (starts at 0)
    is_continue: bool  # Whether this is a continue iteration (multi-step task)
    tool_validation_retry_count: int  # Retry count for tool validation in planner
    has_sql_connector: bool  # True when org has at least one configured SQL connector
    has_sql_knowledge: bool  # True when agent_knowledge contains a SQL connector (POSTGRESQL/SNOWFLAKE/MARIADB)
    has_slack_connector: bool  # True when org has at least one configured Slack connector
    has_slack_knowledge: bool  # True when agent_knowledge contains a Slack connector
    has_code_connector: bool  # True when org has at least one configured repo connector (GitLab/GitHub)
    has_code_knowledge: bool  # True when agent_knowledge contains a repo connector
    has_ui_client: bool  # True when the client can show and answer a question card; gates UI-only tools like ask_user_question
    # Per-tool approvals (`app/agents/agent_loop/tool_approvals.py`).
    client_name: str | None
    is_assistant_chat: bool
    chat_streaming: bool
    tool_approval: dict[str, Any] | None
    # A turn a schedule fired (`app.schedules.firing.scheduled_turn`): its asks wait for the person (ADR-SCH-02 D4).
    schedule_firing: dict[str, Any] | None
    # The request's own Authorization, for a tool that acts in Node as this person (`schedule_create`). Taken out
    # of the state by `AgentContext.from_chat_state`, so it is never kept with it.
    node_authorization: str | None
    # False for an OAuth token or PAT without `skill:write`: the run is not offered `skill_manage`.
    can_write_skills: bool

def _build_tool_to_toolset_map(toolsets: list[dict[str, Any]]) -> dict[str, str]:
    """
    Build a mapping from tool full name to toolset instance ID.

    Maps tool names like "slack.send_message" to their parent toolset instance ID.
    The instance ID is used to look up toolset configs in the state.

    Security: The toolset nodes from the graph DB only contain instanceId, not userId.
    The userId always comes from the authenticated request context.

    Args:
        toolsets: List of toolset objects with tools array and instanceId

    Returns:
        Dictionary mapping tool full name to toolset instanceId
    """
    if not toolsets:
        return {}

    tool_to_toolset = {}
    for toolset in toolsets:
        if isinstance(toolset, dict):
            toolset_name = toolset.get("name", "")
            instance_id = toolset.get("instanceId", "")
            tools = toolset.get("tools", [])
            selected_tools = toolset.get("selectedTools", [])

            # Require instanceId - if missing, skip this toolset
            if not instance_id:
                continue

            # Map tools from expanded tools array
            for tool in tools:
                if isinstance(tool, dict):
                    full_name = tool.get("fullName") or f"{toolset_name}.{tool.get('name', '')}"
                    if full_name:
                        tool_to_toolset[full_name] = instance_id

            # Map tools from selectedTools if no expanded tools
            if not tools and selected_tools:
                for tool_name in selected_tools:
                    full_name = tool_name if "." in tool_name else f"{toolset_name}.{tool_name}"
                    tool_to_toolset[full_name] = instance_id

    return tool_to_toolset


def _extract_tools_from_toolsets(toolsets: list[dict[str, Any]]) -> list[str]:
    """
    Extract list of tool full names from toolsets.

    Args:
        toolsets: List of toolset objects with tools array

    Returns:
        List of tool full names like ["slack.send_message", "jira.create_issue"]
    """
    if not toolsets:
        return []

    tools = []
    for toolset in toolsets:
        if isinstance(toolset, dict):
            toolset_name = toolset.get("name", "")
            toolset_tools = toolset.get("tools", [])
            selected_tools = toolset.get("selectedTools", [])

            # Extract from expanded tools array
            for tool in toolset_tools:
                if isinstance(tool, dict):
                    # Try fullName first, then construct from toolName (schema field), then fallback to 'name'
                    full_name = tool.get("fullName") or f"{toolset_name}.{tool.get('toolName') or tool.get('name', '')}"
                    if full_name:
                        tools.append(full_name)

            # Extract from selectedTools if no expanded tools
            if not toolset_tools and selected_tools:
                for tool_name in selected_tools:
                    full_name = tool_name if "." in tool_name else f"{toolset_name}.{tool_name}"
                    tools.append(full_name)

    return tools


def _extract_knowledge_connector_ids(knowledge: list[dict[str, Any]]) -> list[str]:
    """
    Extract connector IDs from knowledge array for retrieval filtering.
    
    Excludes KB apps (type="KB") since they are handled separately by _extract_kb_app_ids.

    Args:
        knowledge: List of knowledge objects with connectorId and filters

    Returns:
        List of connector IDs to use for knowledge retrieval (excludes KB apps)
    """
    if not knowledge:
        return []

    connector_ids: list[str] = []
    seen: set[str] = set()
    for k in knowledge:
        if isinstance(k, dict):
            # Skip KB apps - they are handled by _extract_kb_app_ids
            if (k.get("type") or "").strip().upper() == "KB":
                continue
                
            connector_id = k.get("connectorId")
            if (
                connector_id
                and isinstance(connector_id, str)
                and connector_id not in seen
            ):
                seen.add(connector_id)
                connector_ids.append(connector_id)

    return connector_ids


def _extract_kb_app_ids(knowledge: list[dict[str, Any]]) -> list[str]:
    """
    Extract KB app IDs from the knowledge array.

    Args:
        knowledge: List of knowledge objects with connectorId and type

    Returns:
        List of KB app ids to use for retrieval filtering
    """
    if not knowledge:
        return []

    kb_ids = []
    for k in knowledge:
        if isinstance(k, dict) and (k.get("type") or "").strip().upper() == "KB":
            connector_id = k.get("connectorId")
            if connector_id:
                kb_ids.append(connector_id)

    return kb_ids


def _build_web_search_tool_config(chat_query: dict[str, Any]) -> dict[str, Any] | None:
    """Build runtime web_search tool config from query payload.

    Priority:
    1. `webSearchConfig` (already resolved server-side from /services/webSearch)
    2. Backward-compatible `webSearch` payload (dict/string)
    """
    resolved_config = chat_query.get("webSearchConfig")
    if isinstance(resolved_config, dict):
        provider = str(resolved_config.get("provider", "")).strip().lower()
        configuration = resolved_config.get("configuration", {})
        if provider:
            others = resolved_config.get("providers")
            from app.web.config import image_settings

            return {
                "provider": provider,
                "configuration": configuration if isinstance(configuration, dict) else {},
                # The other stored providers: search fallbacks and page readers (`app.web.config`).
                "providers": [p for p in others if isinstance(p, dict)] if isinstance(others, list) else [],
                # "Send images to LLM": agent runs build their tools from this dict, not from the
                # resolved config chat mode keeps, so without it they never send images.
                "settings": image_settings(resolved_config.get("settings")),
            }


    return None


def remember_record_ids(
    state: ChatState | dict[str, Any] | None,
    record_ids: Iterable[str],
    names: Mapping[str, str] | None = None,
) -> None:
    """Note that the model has now been shown these Record IDs.

    `dynamic_fetch_full_record` is registered mid-run only once the model
    holds IDs it could legitimately pass to it, so it cannot invent one on
    its first turn (see `agents/agent_loop/hooks/citations.py`). Retrieval
    proves that implicitly by populating `virtual_record_id_to_result`;
    `knowledgegraph.navigate`, `knowledgegraph.lookup_record` and
    `knowledgehub.list_files` surface Record IDs without any citation
    payload to contribute, so they signal it here instead. Without this an
    agent that found its records by walking the hierarchy would have no
    tool able to read them.

    Mutates the existing set in place when present — `state` IS the live
    `AgentContext.tool_state` dict the hook reads.

    `known_record_names` keeps the same ids in the order they were shown,
    with their names when the caller has them, so a fetch of an id that does
    not resolve can point the model back at what it was actually given
    (`knowledge_graph/ops/id_recovery.py`). Only tools that applied the
    user's permissions may write here: that list is shown to the model.
    Within one call the first id counts as the most recent: tools put what
    matters first, so a cap on the list must keep the top of a long listing.
    """
    ordered = list(dict.fromkeys(rid for rid in record_ids if rid))
    # Every record the model is shown is in the answer's label, whatever the state.
    note_shown(records=ordered)
    if state is None or not ordered:
        return
    existing = state.get("known_record_ids")
    if isinstance(existing, set):
        existing.update(ordered)
    else:
        state["known_record_ids"] = set(ordered)

    shown = state.get("known_record_names")
    if not isinstance(shown, dict):
        shown = {}
        state["known_record_names"] = shown
    for rid in reversed(ordered):
        previous = shown.pop(rid, "")
        shown[rid] = (names or {}).get(rid) or previous


def remember_shown_nodes(state: ChatState | dict[str, Any] | None, names: Mapping[str, str]) -> None:
    """Note the ids, with their names ("" when not known), of nodes the model was shown that
    `remember_record_ids` does not hold: apps, record groups, and the path to an opened node.

    Kept apart from `known_record_names` because no fetch can read most of them; navigate opens them all, and
    points back at them when a node_id names nothing (`knowledge_graph/ops/id_recovery.py`). As there, the first
    id of a call counts as the most recent, and only tools that applied the user's permissions may write here.
    """
    if state is None:
        return
    shown = state.get("known_node_names")
    if not isinstance(shown, dict):
        shown = {}
        state["known_node_names"] = shown
    for node_id in reversed([node_id for node_id in names if node_id]):
        previous = shown.pop(node_id, "")
        shown[node_id] = names[node_id] or previous


def remember_shown_results(
    state: ChatState | dict[str, Any] | None,
    results: Iterable[dict[str, Any]],
    virtual_record_id_to_result: Mapping[str, Any],
) -> None:
    """`remember_record_ids` for the records a search actually rendered.

    Takes the rendered blocks rather than the map: the map is filled before
    the results are trimmed, so it can hold records the model never saw.
    """
    names: dict[str, str] = {}
    vrids: list[str] = []
    for entry in results:
        vrid = entry.get("virtual_record_id") or ""
        record = virtual_record_id_to_result.get(vrid)
        if not isinstance(record, dict):
            continue
        vrids.append(vrid)
        rid = record.get("id") or record.get("_key")
        if rid and rid not in names:
            names[rid] = record.get("record_name") or record.get("recordName") or ""
    note_shown(vrids=vrids)
    remember_record_ids(state, names, names=names)


def cleanup_state_after_retrieval(state: ChatState) -> None:
    """
    Clean up state after retrieval phase to reduce memory pollution.
    Removes temporary fields that are no longer needed.
    """
    # Clean up intermediate query processing fields after retrieval
    if state.get("final_results") is not None:
        # These were only needed for retrieval phase
        state["decomposed_queries"] = []
        state["rewritten_queries"] = []
        state["expanded_queries"] = []
        state["web_search_queries"] = []
        state["search_results"] = []  # Keep only final_results

    # Clean up query analysis after it's been used
    if state.get("query_analysis") is not None:
        # Keep only essential info, remove verbose analysis
        analysis = state.get("query_analysis", {})
        state["query_analysis"] = {
            "intent": analysis.get("intent"),
            "complexity": analysis.get("complexity"),
            "needs_tools": analysis.get("needs_tools", False)
        }


def cleanup_old_tool_results(state: ChatState, keep_last_n: int = 10) -> None:
    """
    Clean up old tool results to prevent context pollution.
    Keeps only recent results that are relevant for current conversation.
    """
    all_results = state.get("all_tool_results", [])

    if len(all_results) > keep_last_n:
        # Keep only the last N tool results
        state["all_tool_results"] = all_results[-keep_last_n:]

        # Clear old summaries and warnings
        state["tool_execution_summary"] = {}
        state["tool_repetition_warnings"] = []


# Clients that show question cards and send the answer back: the web app (the desktop app too) and
# Slack. Node names API-token callers `api`; they, like headless runs, have no one to answer.
_CARD_CLIENTS = frozenset({"pipeshub-ai", "slack"})


def build_initial_state(chat_query: dict[str, Any], user_info: dict[str, Any], llm: BaseChatModel,
                        logger: Logger, retrieval_service: RetrievalService, graph_provider: IGraphDBProvider,
                        reranker_service: object | None, config_service: ConfigurationService, model_name: str, model_key: str, org_info: dict[str, Any] = None, graph_type: str = "legacy", *, has_sql_connector: bool, is_multimodal_llm: bool = False, has_slack_connector: bool = False, has_code_connector: bool = False, client_name: str | None = None, entity_vector_store: Any = None) -> ChatState:
    """
    Build the initial state from the chat query and user info.

    Uses the new graph-based toolsets and knowledge format:
    - toolsets: Array of toolset objects with nested tools
    - knowledge: Array of knowledge objects with connectorId and filters

    The tools list is extracted from toolsets for the planner.
    Knowledge connector IDs are used for retrieval filtering.

    has_sql_connector is a required keyword arg: callers must resolve it (via
    has_sql_connector_configured) before building state. This pairs with
    has_sql_knowledge to gate the execute_sql_query tool in tool_system.
    """

    # Get user-defined system prompt or use default
    system_prompt = chat_query.get("systemPrompt", DEFAULT_AGENT_SYSTEM_PROMPT)
    instructions = chat_query.get("instructions")
    # Org-level Custom Instructions (Chat Assistant / Universal Agent Mode only).
    # Real Agent Builder agents leave this unset.
    custom_instructions = chat_query.get("custom_instructions")
    # Additive per-conversation instructions from a linked Project — see
    # ProjectService.buildContext (Node) / applyProjectContext. Rendered as
    # its own prompt section, never merged into system_prompt/instructions,
    # so it never touches a real Agent Builder agent's identity.
    project_instructions = chat_query.get("projectInstructions")
    project_id = chat_query.get("projectId")
    project_tools_selected = bool(chat_query.get("projectToolsSelected"))
    timezone = chat_query.get("timezone")
    current_time = chat_query.get("currentTime")
    locale = chat_query.get("locale")
    output_file_path = chat_query.get("outputFilePath")

    # Get toolsets and knowledge from the new graph-based format
    toolsets = chat_query.get("toolsets", [])  # Array of toolset objects with tools
    knowledge = chat_query.get("knowledge", [])  # Array of knowledge objects with connectorId, filters

    # Extract tools list from toolsets for the planner
    tools = _extract_tools_from_toolsets(toolsets) if toolsets else chat_query.get("tools")

    # Build tool-to-toolset mapping for looking up configs during execution
    tool_to_toolset_map = _build_tool_to_toolset_map(toolsets) if toolsets else {}

    # Get toolset configs from the chat query (pre-loaded from etcd by the endpoint)
    toolset_configs = chat_query.get("toolsetConfigs", {})

    # Build filters based on knowledge and other criteria
    filters = chat_query.get("filters", {})

    # Extract apps (connector IDs) from knowledge for retrieval
    apps = _extract_knowledge_connector_ids(knowledge) if knowledge else filters.get("apps", None)
    # Extract KB app IDs from knowledge array
    kb = _extract_kb_app_ids(knowledge) if knowledge else filters.get("kb", None)
    # Store the original knowledge array in state so tool_system and nodes can check it
    agent_knowledge = knowledge if knowledge else []

    # Compute has_knowledge once — filters out the NO_KB_SELECTED sentinel
    real_kb = [k for k in (kb or []) if k and k != "NO_KB_SELECTED"]
    # A selection below app level is knowledge too, with or without a whole app.
    has_selection = any(filters.get(key) for key in SELECTION_FILTER_KEYS)
    has_knowledge = bool(real_kb or apps or agent_knowledge or has_selection)
    
    has_sql_knowledge = agent_knowledge_has_sql_connector(agent_knowledge)
    has_slack_knowledge = agent_knowledge_has_slack_connector(agent_knowledge)
    has_code_knowledge = agent_knowledge_has_code_connector(agent_knowledge)

    logger.debug(f"toolsets: {len(toolsets)} loaded")
    logger.debug(f"knowledge: {len(knowledge)} sources")
    logger.debug(f"apps (from knowledge): {apps}")
    logger.debug(f"kb: {kb}")
    logger.debug(f"tools (from toolsets): {tools}")
    logger.debug(f"tool_to_toolset_map: {tool_to_toolset_map}")

    return {
        "query": chat_query.get("query", ""),
        "limit": chat_query.get("limit", 50),
        "messages": [],  # Will be populated in prepare_prompt_node
        "previous_conversations": chat_query.get("previous_conversations") or chat_query.get("previousConversations") or [],
        **get_chat_extension().chat_state_fields(chat_query),
        "quick_mode": chat_query.get("quickMode", False),
        "filters": filters,
        "retrieval_mode": chat_query.get("retrievalMode", "HYBRID"),
        "chat_mode": chat_query.get("chatMode", "standard"),
        "graph_type": graph_type,

        # Query analysis (will be populated by analyze_query_node)
        "query_analysis": None,

        # Original query processing (now optional - may not be used)
        "decomposed_queries": [],
        "rewritten_queries": [],
        "expanded_queries": [],
        "web_search_queries": [],

        # Search results (conditional)
        "search_results": [],
        "final_results": [],

        # User and response data
        "user_info": user_info,
        "org_info": org_info or None,
        "response": None,
        "error": None,
        "org_id": user_info.get("orgId", ""),
        "user_id": user_info.get("userId", ""),
        "artifact_owner_user_id": chat_query.get("artifact_owner_user_id") or user_info.get("userId", ""),
        "knowledge_user_id": chat_query.get("knowledgeUserId") or user_info.get("userId", ""),
        "service_agent": bool(chat_query.get("service_agent")),
        "cache_principal_id": chat_query.get("cache_principal_id") or f"user:{user_info.get('userId', '')}",
        "user_email": user_info.get("userEmail", ""),
        "send_user_info": user_info.get("sendUserInfo", True),
        "conversation_id": chat_query.get("conversationId"),
        "harness_run_id": chat_query.get("harnessRunId"),
        "harness_checkpoint_store": chat_query.get("harnessCheckpointStore"),
        "virtual_filesystem": chat_query.get("harnessVirtualFileSystem"),
        "acl_version": chat_query.get("aclVersion"),
        "run_id": chat_query.get("runId"),
        "llm": llm,
        "logger": logger,
        "retrieval_service": retrieval_service,
        "graph_provider": graph_provider,
        "reranker_service": reranker_service,
        "config_service": config_service,
        "entity_vector_store": entity_vector_store,
        "model_name": model_name,
        "model_key": model_key,

        # Enhanced features - using new graph-based format
        "system_prompt": system_prompt,
        "instructions": instructions,
        "custom_instructions": custom_instructions,
        "response_language": chat_query.get("response_language"),
        "project_instructions": project_instructions,
        "project_id": project_id,
        "project_tools_selected": project_tools_selected,
        "timezone": timezone,
        "current_time": current_time,
        "admitted_on": chat_query.get("admittedOn"),
        "locale": locale,
        "apps": apps,  # Extracted from knowledge connector IDs
        "kb": kb,
        "agent_knowledge": agent_knowledge,
        PICKED_SOURCES_KEY: chat_query.get("pickedSourceIds"),
        PICKED_FILES_KEY: chat_query.get("pickedFileIds"),
        THIS_RUN_FILES_KEY: bool(chat_query.get("thisRunFilesOnly")),
        "agent_skills": chat_query.get("skills"),
        "agent_owner_key": chat_query.get("agentOwnerKey"),
        "connector_configs": chat_query.get("connector_configs") or {},
        "has_knowledge": has_knowledge,
        # connector_instances: Deprecated - use toolsets instead
        "tools": tools,  # Extracted from toolsets
        "web_search_config": _build_web_search_tool_config(chat_query),
        # Applies only with web search on; AgentContext.from_chat_state checks that.
        "deep_research": bool(chat_query.get("deepResearch")),
        "web_search_unset": bool(chat_query.get("webSearchUnset")),
        "output_file_path": output_file_path,
        "tool_to_connector_map": None,  # Deprecated - use tool_to_toolset_map

        # Tool calling specific fields - direct execution
        "pending_tool_calls": False,
        "tool_results": None,
        "all_tool_results": [],

        # Planner-based execution fields
        "execution_plan": None,
        "planned_tool_calls": [],
        "completion_data": None,

        # Enhanced tool result tracking
        "tool_execution_summary": {},
        "tool_data_available": {},
        "tool_repetition_warnings": [],
        "data_sufficiency": {},

        # Loop detection and graceful handling
        "force_final_response": False,
        "loop_detected": False,
        "loop_reason": None,

        # Web search specific fields
        "web_records": [],
        "web_search_template_context": None,

        # Pure registry integration - no executor dependency
        "available_tools": None,
        "tool_configs": None,
        "registry_tool_instances": {},

        # Toolset-based tool execution (graph-based)
        "tool_to_toolset_map": tool_to_toolset_map,
        "toolset_configs": toolset_configs,
        "agent_toolsets": toolsets,

        # MCP servers (resolved by agent.py's chat handler; see ChatState field comments)
        "mcp_servers": chat_query.get("mcpServers", []),
        "mcp_server_configs": chat_query.get("mcpServerConfigs", {}),
        "api_toolset_tools": chat_query.get("apiToolsetTools", []),
        "unavailable_tools": chat_query.get("unavailableTools") or [],
        # Deliberately NOT pre-seeded here (unlike most other fields above) — same reason
        # `toolset_load_failures` isn't: `AgentContext.model_post_init()`'s `setdefault()`
        # only makes this dict and `context.mcp_tool_load_failures` the SAME list object
        # when the key is still absent at that point. Pre-seeding it here would leave the
        # two as separate lists, silently hiding every failure `MCPToolProvider` appends.

        # Service account flag
        "is_service_account": bool(chat_query.get("is_service_account", False)),
        "credential_owner": chat_query.get("credentialOwner"),
        "history_label": chat_query.get("historyLabel"),
        "sources_given": chat_query.get("sourcesGiven"),
        "asker_sources": chat_query.get("askerSources"),
        "resolved_flow_rules": chat_query.get("resolvedFlowRules"),
        "is_placeholder_agent": bool(
            chat_query.get("isPlaceholderAgent", False)
        ),

        # Knowledge retrieval processing fields
        "virtual_record_id_to_result": {},
        "known_record_ids": set(),
        "known_record_names": {},
        "known_node_names": {},
        "record_label_to_uuid_map": {},
        "qna_message_content": None,
        "blob_store": BlobStorage(logger=logger, config_service=config_service, graph_provider=graph_provider),
        "is_multimodal_llm": is_multimodal_llm,
        "citation_ref_mapper": None,

        # TEMPORARY token-savings experiment — see `RecordIdShortener` in
        # `utils/chat_helpers.py`. Opt-in, disabled by default: knowledge
        # tools only create a shortener when this is True.
        "enable_record_id_shortening": bool(
            chat_query.get("enable_record_id_shortening")
            or chat_query.get("enableRecordIdShortening")
        ),
        "include_retrieval_context": bool(
            chat_query.get("include_retrieval_context")
            or chat_query.get("includeRetrievalContext")
        ),
        "keyword_search_budget": (
            chat_query.get("keyword_search_budget")
            or chat_query.get("keywordSearchBudget")
        ),
        # The turn's dates (``turn_filters``): every knowledge search of the turn stays inside them.
        TURN_TIME_RANGE_STATE_KEY: chat_query.get(TURN_TIME_RANGE_KEY),
        "code_vector_scope": (
            chat_query.get("code_vector_scope")
            or chat_query.get("codeVectorScope")
        ),
        "review_strict": False,
        "chosen_record_ids": (),
        "chosen_records_unavailable": False,
        "review_notice_due": False,

        # Attachments (uploaded images/PDFs from client)
        "attachments": chat_query.get("attachments", []),
        "resolved_attachment_blocks": None,

        # Reflection and retry fields (for intelligent error recovery)
        "reflection": None,
        "reflection_decision": None,
        "retry_count": 0,
        "max_retries": 1,
        "is_retry": False,
        "execution_errors": [],

        # Multi-step iteration tracking
        "iteration_count": 0,
        "max_iterations": 3,
        "is_continue": False,
        "tool_validation_retry_count": 0,
        "has_sql_connector": has_sql_connector,
        "has_sql_knowledge": has_sql_knowledge,
        "has_slack_connector": has_slack_connector,
        "has_slack_knowledge": has_slack_knowledge,
        "has_code_connector": has_code_connector,
        "has_code_knowledge": has_code_knowledge,
        "has_ui_client": client_name in _CARD_CLIENTS,
        "client_name": client_name,
        "agent_key": chat_query.get("agentKey"),
        "is_assistant_chat": bool(chat_query.get("isAssistantChat", False)),
        "chat_streaming": chat_query.get("chatStreaming", True) is not False,
        "tool_approval": chat_query.get("toolApproval"),
        "card_answers": chat_query.get("answers"),
        "open_card_reply": chat_query.get("openCardReply"),
        "answer_choice": chat_query.get("answerChoice"),
        "schedule_firing": chat_query.get("scheduleFiring"),
        "node_authorization": chat_query.get("nodeAuthorization"),
        "can_write_skills": chat_query.get("canWriteSkills", True) is not False,
    }
