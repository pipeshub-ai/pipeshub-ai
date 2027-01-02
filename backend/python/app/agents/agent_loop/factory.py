"""`PipesHubAgentFactory`: Phase 7 — assembles an agent-loop `Agent` +
`AgentRuntime` from PipesHub's per-request `AgentContext`, wiring together
every adapter-layer piece built in Phases 2-6:

- `LangChainTransport` (Phase 2) registered under the `"langchain"` provider
- `PipesHubToolLoader` (Phase 3) for the per-request `ToolRegistry`
- `PipesHubPromptBuilder` (Phase 4) for the system prompt
- Phase 5's hook middleware (tool blocking, citation tracking, conversation
  memory, result accumulation, `ask_user_question` SSE)
- `SSEEventEmitter` (this phase) for real-time tool-orchestration events
- `router.select_loop_and_goal()` (this phase + intent) for `chatMode` ->
  `LoopStrategy` + the resolved `ModeDefinition` (`modes.py`), AND (every
  mode) the intent-parsed `Goal` the agent runs with — see `intent.py` for
  the merged intent+routing call
- Mode-driven composition, keyed off the resolved `ModeDefinition` (see
  `modes.py` for the current catalog), never off `isinstance(loop, ...)`:
  - `loop_kind == "orchestrator"` (deep): the top-level `spec.tool_names`
    is narrowed to the four coordination tools (`create_plan`/
    `critique_plan`/`spawn_agent`/`verify_result` — registered onto the
    request's `tool_registry` here) and `AgentRuntime.spec_factory` is
    wired so `spawn_agent` can resolve a domain "role" string into a
    scoped child `AgentSpec` — see `loops/orchestrator.py` for the full
    Decompose/Critique/Dispatch/Verify design rationale. When
    `compose_domain_agents` is also set (deep's catalog entry always has
    it on), the spawn pool becomes composed domain-agent delegates +
    residual instead of the raw flat tool list.
  - `compose_domain_agents` (react/planExecute; off for quick): for every
    OTHER loop kind, the top-level `spec.tool_names` is narrowed to a
    handful of `AgentTool` delegates (coding/web/internal-search) plus
    whatever tools no domain claimed —
    `plan_domain_agents()` runs BEFORE `select_loop_and_goal()` so the
    `planExecute` mode's planner is steered with the same composed names
    the executing agent ends up with, and `register_domain_agents()` runs
    after the `AgentRuntime` exists to actually build/register the child
    specs. Quick mode skips this entirely and keeps the flat registry.

Deliberately minimal on the `AgentRuntime` side (`budget`/stores/etc. all
left `None`) — this migration keeps PipesHub's existing storage backends
(no SQLite, no new databases; see the plan's Design Constraints), so none
of agent-loop's optional persistence stores apply here.
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import TYPE_CHECKING, Any

from app.agent_loop_lib.agent import Agent
from app.agent_loop_lib.agent.spec import AgentSpec, ModelSpec
from app.agent_loop_lib.context.pipeline import ContextProfile, build_context_pipeline
from app.agent_loop_lib.core.messages import (
    AssistantMessage,
    Message,
    ToolCall,
    ToolMessage,
    ToolMessageMeta,
    UserMessage,
    dedupe_tool_call_ids,
)
from app.agent_loop_lib.events.base import CompositeEmitter
from app.agent_loop_lib.hooks.events import HookEvent
from app.agent_loop_lib.hooks.middleware.builtin.artifact_registration import (
    shape_artifact_registration,
)
from app.agent_loop_lib.hooks.middleware.builtin.auto_compact import (
    make_llm_summarizer,
)
from app.agent_loop_lib.hooks.registry import HookRegistry
from app.agent_loop_lib.runtime.runtime import AgentRuntime
from app.agent_loop_lib.sandbox.coding.settings import SandboxUnavailableError
from app.agent_loop_lib.tools.builtin.data.retrieve_artifact import (
    RetrieveArtifactContentTool,
)
from app.agent_loop_lib.tools.builtin.sandbox.coding_sandbox import CodingSandboxTool
from app.agent_loop_lib.transport.opik_tracing import (
    resolve_opik_gate,
    traced_transport_factory,
)
from app.agent_loop_lib.transport.prompt_cache import CacheScope, PromptCacheSettings
from app.agent_loop_lib.transport.registry import TransportRegistry
from app.agents.actions.dashboards.tools import register_dashboard_tools
from app.agents.actions.knowledge_graph.ops.fetch import FETCH_RECORD_TOOL_NAME
from app.agents.actions.knowledge_graph.ops.timeline import TIMELINE_TOOL_NAME
from app.agents.agent_loop import parked_turn
from app.agents.agent_loop.agent_call_events import ModelCallRequest, principal_key
from app.agents.agent_loop.artifact_store import build_artifact_store
from app.agents.agent_loop.cancellation_transport import with_cancellation
from app.agents.agent_loop.card_answers import (
    CardAnswer,
    answer_uuids,
    asked_uuids,
    card_selections_text,
    checked_card_answers,
)
from app.agents.agent_loop.compact_prompt import (
    CompactPromptBuilder,
    grant_profile_tools,
)
from app.agents.agent_loop.direct_transport import build_direct_transport
from app.agents.agent_loop.domain_agents import (
    plan_domain_agents,
    register_domain_agents,
)
from app.agents.agent_loop.history_window import (
    HISTORY_SHARE,
    attachment_stub,
    earlier_attachment_chars,
    exchange_tokens,
    omitted_note,
    plan_history,
    reduce_exchange,
    share_tokens,
    split_exchanges,
)
from app.agents.agent_loop.hooks import (
    CitationCollector,
    RepeatedReadGuard,
    ToolErrorTracker,
    artifact_context_reminder,
    ask_in_text_recovery,
    ask_user_question_gate,
    ask_user_question_sse,
    attachment_rehydration,
    citation_tracking,
    code_graph_unlock_after_tools,
    code_graph_unlock_on_turn,
    completion_gate,
    progressive_entity_tools,
    # repo_instructions_after_tools,
    # repo_instructions_on_turn,
    resolve_attachments_for_goal,
    resolve_history_attachments,
    result_accumulation,
    retrieval_context_emission,
    retry_with_status,
    seed_visible_tools_from_history,
    selected_nodes_prompt,
    shape_image_injection,
    stash_tool_call_metadata,
    sync_visible_tools_for_prompt,
)
from app.agents.agent_loop.hooks.attachment_resolver import default_message_budget
from app.agents.agent_loop.hooks.context_reduction import report_context_reduction
from app.agents.agent_loop.hooks.flow_guard import build_legacy_flow_guard
from app.agents.agent_loop.hooks.progressive_tools import (
    ENTITY_TOOL_NAMES,
    PROGRESSIVE_TOOL_NAMES,
    RECORD_QUERY_TOOL_NAME,
    progressive_tool_name,
)
from app.agents.agent_loop.hooks.provider_failures import provider_failures
from app.agents.agent_loop.hooks.unnamed_sources import keep_unnamed_sources_out
from app.agents.agent_loop.image_guard import with_image_cap
from app.agents.agent_loop.knowledge_graph_policy import (
    SEARCH_BY_ENTITIES_TOOL_NAME,
    decide_knowledge_graph_policy,
    entity_tools_granted,
    knowledge_graph_policy_in,
)
from app.agents.agent_loop.langchain_transport import LangChainTransport
from app.agents.agent_loop.lazy_tools_wiring import (
    CONNECTORS_PARENT,
    LAZY_ONLY_TOOL_NAMES,
    META_TOOL_NAMES,
    lazy_tools_enabled,
    lazy_tools_scope,
    make_lazy_tools_decider,
    make_lazy_tools_planner,
    register_lazy_tool_meta_tools,
    register_tool_preloading,
)
from app.agents.agent_loop.loops.orchestrator import (
    COORDINATION_TOOL_NAMES,
    COORDINATOR_MEMORY_TOOLS,
    COORDINATOR_QUESTION_TOOLS,
    domain_spec_factory,
    install_phase_gate,
    register_coordination_tools,
)
from app.agents.agent_loop.loops.plan_execute import (
    PLANNING_TOOL_NAMES,
    register_planning_tools,
)
from app.agents.agent_loop.mcp_tool_loader import MCPToolProvider
from app.agents.agent_loop.model_call_interceptor import (
    model_fingerprint,
    with_model_call_interceptor,
)
from app.agents.agent_loop.not_connected_tools import register_not_connected_tools
from app.agents.agent_loop.openapi_tool_loader import OpenAPIToolProvider
from app.agents.agent_loop.output_cap_transport import (
    max_turn_output_chars,
    with_output_cap,
)
from app.agents.agent_loop.period_summary import period_summary_hint
from app.agents.agent_loop.private_turn import (
    MESSAGE_BUDGET_STATE_KEY,
    private_stream_text,
    seed_private_history,
    shown_record_ids,
    turn_profile,
)
from app.agents.agent_loop.prompt_builder import (
    PipesHubPromptBuilder,
    with_member_lookup,
)
from app.agents.agent_loop.prompt_cache import cache_strategy_for
from app.agents.agent_loop.protocol.agui_emitter import AGUIEventEmitter
from app.agents.agent_loop.protocol.transcript_collector import TranscriptCollector
from app.agents.agent_loop.resume import (  # noqa: F401  (re-exported)
    ASK_USER_QUESTION_RESUME_PREFIX,
    _answered_questions,
    _asked_questions,
    _turn_asked_questions,
    any_card_shown,
    card_already_answered,
    cards_in_request,
    is_ask_user_question_resume_query,
    is_open_card_reply,
    is_typed_card_reply,
    last_real_user_query,
    questions_asked_in_request,
)
from app.agents.agent_loop.router import select_loop_and_goal
from app.agents.agent_loop.sandbox_bridge import (
    build_coding_sandbox_manager,
    register_coding_sandbox_hooks,
    register_coding_sandbox_tools,
    sandbox_network_enabled,
)
from app.agents.agent_loop.schedule_tool import register_schedule_tool
from app.agents.agent_loop.server_lists import open_server_lists, with_server_lists
from app.agents.agent_loop.skills.labelled_manager import RequestSkillManager
from app.agents.agent_loop.skills.provenance import RequestSkillProvenance
from app.agents.agent_loop.skills_wiring import (
    DOMAIN_SHARED_SKILL_TOOL_NAMES,
    build_skill_manager,
    catalog_size,
    register_skill_learning,
    register_skill_preloading,
    register_skill_tools,
    skills_enabled,
)
from app.agents.agent_loop.sse_emitter import SSEEventEmitter
from app.agents.agent_loop.text_tool_calls import with_text_tool_calls
from app.agents.agent_loop.tool_approvals import (
    WAITING_PREFIX,
    approval_gate,
    begin_resume,
    hold_history,
    resume_parked_call,
)
from app.agents.agent_loop.tool_approvals import (
    is_resume_query as is_tool_approval_resume_query,
)
from app.agents.agent_loop.tool_loader import (
    PipesHubToolLoader,
    note_sandbox_unavailable,
)
from app.agents.agent_loop.tool_summarizer import PipesHubToolSummarizer
from app.agents.agent_loop.usage_transport import with_usage_reporting
from app.agents.mcp.service import is_mcp_enabled
from app.modules.agents.chat_extension import HistoryTurnRenderer, get_chat_extension
from app.modules.agents.privacy.hooks import install_label_hooks
from app.modules.agents.privacy.ledger import (
    current_ledger,
    note_history_results,
    note_tool_finished,
    note_tool_started,
)
from app.modules.agents.privacy.sources_read import sources_read_of_state
from app.modules.agents.privacy.transport import with_ledger
from app.services.featureflag.platform_settings import (
    is_agent_harness_on,
    is_skills_enabled,
)
from app.utils.citations import rewrite_request_refs
from app.utils.env_utils import env_positive_int
from app.utils.image_policy import resolve_image_policy
from app.utils.logging_fields import log_event, log_once
from app.utils.render_budget import fetch_result_cap
from harness_core.context.results import RESULT_CAP_STATE, loop_result_cap


def _register_final_answer_if_enabled(tool_registry: "ToolRegistry") -> None:
    """Register FinalAnswerTool when PIPESHUB_ENABLE_FINAL_ANSWER is set."""
    from app.agent_loop_lib.tools.builtin.planning.final_answer import (
        FinalAnswerTool,
        final_answer_enabled,
    )
    if final_answer_enabled():
        tool_registry.register_tool(FinalAnswerTool())
from app.modules.agents.qna.tool_system import code_execution_enabled  # noqa: E402
from app.modules.agents.qna.turn_outcome import (  # noqa: E402
    FAILED,
    SOURCE_REMOVED,
    STOPPED,
    UNANSWERED_ANSWER,
    replayed_answer,
)

if TYPE_CHECKING:
    from langchain_core.language_models.chat_models import BaseChatModel

    from app.agent_loop_lib.core.types import Goal
    from app.agent_loop_lib.hooks.middleware.context import ToolCallContext
    from app.agent_loop_lib.hooks.middleware.pipeline import Middleware
    from app.agent_loop_lib.tools.registry import ToolRegistry
    from app.agent_loop_lib.transport.base import LLMTransport
    from app.agents.actions.internal_tools.intrim_tools import AskUserQuestionItemInput
    from app.agents.agent_loop.context import AgentContext
    from app.agents.chat_modes.private_mode import ChatProfile

logger = logging.getLogger(__name__)

# Navigation tool names shared with every domain agent so children can resolve
# identifiers and browse the graph without being routed through the parent.
_DOMAIN_SHARED_NAV_TOOL_NAMES: frozenset[str] = frozenset({
    "knowledgegraph__navigate",
    "knowledgegraph__lookup_record",
})

# Code structure is cross-cutting: the exploring agent is where code questions
# land, and routing them back through the parent costs a turn and loses the
# child's context. The full codegraph set ships as shared so a search that
# unlocks the toolset can walk edges and read symbols without another
# delegation.
#
# SHARED, never claimed. `plan_domain_agents` claiming is exclusive, so listing
# these on a definition would take them OFF the parent -- flipping
# `surfaces.code_graph` to False and deleting the tool's own entry from the
# parent's source list. Shared names never enter `claimed`, which is the same
# mechanism `_DOMAIN_SHARED_NAV_TOOL_NAMES` relies on.
_DOMAIN_SHARED_CODE_TOOL_NAMES: frozenset[str] = frozenset({
    "codegraph__query_code_graph",
    "codegraph__get_neighbour",
    "codegraph__read_code",
    "codegraph__find_symbol_path",
    "codegraph__search_code",
    "codegraph__outline",
    "codegraph__impact",
    "codegraph__impact_of_diff",
    "codegraph__history",
    "codegraph__entry_points",
})
# The named-entity and typed-value tools, SHARED with the exploration child
# (`reads_entities`) the same way: the child explores "documents over $50k" or
# "everything naming Acme" with them, and the parent keeps them. Filtered
# through `_initial_entity_tool_grant` per request before the child's prompt
# is built, so the child is never told about a tool it does not hold.
_DOMAIN_SHARED_ENTITY_TOOL_NAMES: frozenset[str] = frozenset({
    "knowledgegraph__search_entities",
    SEARCH_BY_ENTITIES_TOOL_NAME,
    "knowledgegraph__find_records_by_entity",
    "knowledgegraph__find_records_by_value",
    "knowledgegraph__find_co_mentioned_entities",
})
# Tools a deployment switch adds to the knowledge tools. Not counted toward
# the lazy-disclosure threshold, so turning one on never hides web search or
# connector tools behind fetch_tools for a request that was eager without it.
_SWITCHED_TOOL_NAMES: frozenset[str] = frozenset({SEARCH_BY_ENTITIES_TOOL_NAME, TIMELINE_TOOL_NAME})

# Matches nodes.py's ReAct/planner loop cap (`MAX_ITERATIONS` — see
# tool_system.py / react_agent_node's `recursion_limit`); kept as one named
# constant here rather than a magic number in `create()`.
_MAX_TURNS = 15
# A model's tokens reach the client joined into pieces this many seconds apart: 25 a second read as smoothly as one
# per token, and every piece costs its way to the browser the same, however short it is.
PIECE_INTERVAL_S = 0.04
# Deep research searches, reads and cross-checks before answering; its web budget bounds the cost.
_DEEP_RESEARCH_MAX_TURNS = 30
MAX_TURNS_ENV_VAR = "PIPESHUB_AGENT_MAX_TURNS"
DEEP_RESEARCH_MAX_TURNS_ENV_VAR = "PIPESHUB_AGENT_MAX_TURNS_DEEP_RESEARCH"
# Long tasks (a coding benchmark, a large migration) need more turns than a chat; the ceiling keeps a stray extra
# digit from letting one request run, and bill, for thousands of model calls.
_MAX_TURNS_CEILING = 200


def _max_turns(deep_research: bool) -> int:  # noqa: FBT001
    """The root agent's turn cap, read per request so an operator's change applies without a restart.
    A value below 1 or not a number falls back to the default (logged once per process); one above the ceiling
    is clamped. Classic chat only: a harness run keeps its policy's `budgets.maxTurns`."""
    if deep_research:
        return min(env_positive_int(DEEP_RESEARCH_MAX_TURNS_ENV_VAR, _DEEP_RESEARCH_MAX_TURNS, once=True), _MAX_TURNS_CEILING)
    return min(env_positive_int(MAX_TURNS_ENV_VAR, _MAX_TURNS, once=True), _MAX_TURNS_CEILING)

#: Traversal results L3 keeps past its turn window. A walk spans more turns
#: than the window holds, and each hop is the address the next one needs —
#: clearing an earlier hop strands the walk. Measured on the eval fixture
#: (A-8-result-size): a one-hop walk is ~3KB median / 7KB p90, a two-hop walk
#: ~15KB / 22KB, a symbol read under 1KB. A run of two-hop walks is the costly
#: case; L4-L7 still compact by budget, which bounds it. `query_code_graph` is
#: deliberately absent — its listings are re-callable, not something to carry.
_CODE_TRAVERSAL_TOOLS = frozenset({
    "codegraph__get_neighbour",
    "codegraph__read_code",
    "codegraph__find_symbol_path",
    # A walk too, grouped by file; and an outline is a few hundred bytes.
    "codegraph__impact",
    "codegraph__impact_of_diff",
    "codegraph__outline",
})


DIRECT_TRANSPORT = "direct"
LANGCHAIN_TRANSPORT = "langchain"


def _transport_provider() -> str:
    """Which registered transport the agent loop talks through.

    Two values only: "langchain" (default) or "direct", the provider's own SDK,
    which skips the per-token AIMessageChunk validation LangChain does. It stays
    a binary switch because a deployment chooses *how* it talks to providers;
    *which* provider a request uses comes from the model it selected, and
    `build_direct_transport` resolves that per request.

    "azure_direct" is accepted as a deprecated alias so existing deployments,
    compose files and load-test scripts keep working across the rename.

    Read per call rather than cached so a mode can be switched by restarting the
    service, without a rebuild.
    """
    raw = os.getenv("PIPESHUB_AGENT_TRANSPORT", LANGCHAIN_TRANSPORT).strip().lower()
    if raw in ("azure_direct", DIRECT_TRANSPORT):
        return DIRECT_TRANSPORT
    # Anything else -- a typo, a stale value, different casing -- would reach
    # TransportRegistry.resolve and raise RegistryError, failing every turn.
    # A misconfigured env var should cost the optimisation, not the service.
    if raw and raw != LANGCHAIN_TRANSPORT and log_once("agent_wiring.unknown_transport"):
        log_event(logger, "agent_transport.unknown", level=logging.WARNING, using=LANGCHAIN_TRANSPORT)
    return LANGCHAIN_TRANSPORT


# Phase-1 auto-compact (gentle): protects up to 70% of budget in the tail,
# summarizes only the oldest portion. Phase-2 (aggressive): if still over
# budget, shrinks tail to 40%, forcing more into the summary.
_AUTO_COMPACT_TAIL_RATIOS = (0.70, 0.40)

#: Tool results no context layer summarises or shortens (context/protection.py).
#: Plans are what a plan-execute run follows. Web search/fetch results carry
#: Citation IDs (`url/Citation ID: ...`) and fetch_full_record results carry
#: the [refN] markers AnswerFinalizer builds citations from: both are readable
#: only from the result itself, so shortening one makes every citation the
#: model already saw unciteable. Artifact compaction (L2) may still replace an
#: old one with its retrievable artifact reference.
_PROTECTED_TOOLS = frozenset({
    "create_plan", "critique_plan",
    "dynamic__web_search", "dynamic__fetch_url",
    FETCH_RECORD_TOOL_NAME,
})


def _chat_context_profile(
    context: "AgentContext", transport_registry: Any, model_name: str,  # noqa: ANN401
    *, reduce_history: bool = True, harness_on: bool = True,
) -> ContextProfile:
    """The chat agent's PRE_MODEL profile for `build_context_pipeline`. ``reduce_history=False`` leaves out the
    layers that cut history (L2-L8): a durable run reduces it only through its journaled ladder. ``harness_on=False``
    (the org's harness off, ADR-OPS-08) reports no reduction, as a release without the harness did not."""
    # Fetch sized by characters gets a cap equal to its own budget, so the
    # shared 64K cap never cuts a fetch in the middle.
    fetch_cap = fetch_result_cap(context.context_length)
    return ContextProfile(
        protected_tools=_PROTECTED_TOOLS,
        clearing_kept_tools=_CODE_TRAVERSAL_TOOLS,
        summarizer=(
            make_llm_summarizer(transport_registry, "langchain", model_name)
            if transport_registry is not None and turn_profile(context).side_call("compaction") else None
        ),
        image_injectors=(shape_image_injection(context),),
        # Measures what L4-L9 take off the request and tells the person (QAFIX4).
        before_history=(report_context_reduction(context),) if reduce_history and harness_on else (),
        max_result_chars=loop_result_cap(context.tool_state.get(RESULT_CAP_STATE)),
        tool_caps={FETCH_RECORD_TOOL_NAME: fetch_cap} if fetch_cap else {},
        disabled=frozenset() if reduce_history else _HISTORY_LAYERS,
        artifact_keep_last_n_turns=2,
        auto_compact_tail_ratios=_AUTO_COMPACT_TAIL_RATIOS,
    )


# The layers that cut history, left out of a durable run's pipeline.
_HISTORY_LAYERS = frozenset({
    "artifact_compaction", "tool_result_clearing", "loop_compaction", "deterministic_compact",
    "auto_compact", "sliding_window", "synthesis_guard",
})


def _composed_agents_enabled() -> bool:
    """Kill-switch for domain-agent composition (see `domain_agents.py`) —
    customer-facing setting, exists so a deployment can fall back to the
    flat all-tools agent without a code change."""
    return os.getenv("PIPESHUB_USE_COMPOSED_AGENTS", "true").strip().lower() == "true"


# Results L3 (and, with the context compiler, the clear rung) never clear: the plan tools'
# results are the plan; WebToolAdapter's Citation IDs (`url/Citation ID: ...`) are only
# readable from the result itself, so clearing it makes every citation the model already saw
# unciteable on a later turn (`shape_artifact_compaction` still summarizes these after
# `keep_last_n_turns=2`; see `_find_web_record_by_url`'s page-level fallback); fetch_full_record
# results carry the [refN] markers AnswerFinalizer needs to build citations; code-graph walks
# need each earlier hop (`_CODE_TRAVERSAL_TOOLS`).
UNCLEARED_RESULT_TOOLS = frozenset({
    "create_plan", "critique_plan",
    "dynamic__web_search", "dynamic__fetch_url",
    "knowledgegraph__fetch_record",
}) | _CODE_TRAVERSAL_TOOLS


def _initial_entity_tool_grant(tool_names: list[str], context: "AgentContext") -> list[str]:
    """Entity tools are hidden when no entity store is wired (they could only
    fail) or the request's knowledge-graph mode has none. Otherwise they are
    granted from the start: a chat's tool list is fixed at its first request
    (R4), and ``find_records_by_entity``'s own description says it takes an
    entityId from ``search_entities``. Only this request's listing tool is
    granted: ``find_records`` and ``find_records_by_entity`` overlap."""
    if not entity_tools_granted(context.tool_state):
        # find_records reads the graph alone, and in record-query mode it is the only listing tool left.
        kept = {RECORD_QUERY_TOOL_NAME} if knowledge_graph_policy_in(context.tool_state).record_query else set()
        return [n for n in tool_names if n not in ENTITY_TOOL_NAMES - kept]
    listing = progressive_tool_name(context.tool_state)
    return [n for n in tool_names if n not in PROGRESSIVE_TOOL_NAMES - {listing}]


def session_tool_grant(tool_names: list[str], context: "AgentContext", registry: "ToolRegistry") -> list[str]:
    """A grant with what the loop used to grant mid-run already in it, since a chat's tool list is fixed at its
    first request (R4): the entity tools (``_initial_entity_tool_grant``), and ``fetch_record``, which the loop
    granted once any tool returned records. Which tool will return records is not known until one does, so every
    agent with tools gets it, except deep mode's orchestrator, whose grant stays its coordination tools (the tool is
    registered for its children, granted to none but this agent). Its description says it reads a record a search
    returned."""
    from app.agents.agent_loop.hooks.citations import (
        _FETCH_FULL_RECORD_TOOL_NAME,  # pyright: ignore[reportPrivateUsage]
        register_fetch_full_record,
    )

    names = _initial_entity_tool_grant(tool_names, context)
    if not names:
        return names
    register_fetch_full_record(context, registry)
    if set(names) <= {*COORDINATION_TOOL_NAMES, *COORDINATOR_QUESTION_TOOLS, *COORDINATOR_MEMORY_TOOLS} or _FETCH_FULL_RECORD_TOOL_NAME in names:
        return names
    return [*names, _FETCH_FULL_RECORD_TOOL_NAME]


def cache_scope_for(context: "AgentContext") -> CacheScope:
    """Whose provider prompt caches this run may share: its org and the
    authenticated caller (`AgentContext.cache_principal_id`), never `user_id`,
    which for a service agent is the identity it runs as and is shared by every caller."""
    return CacheScope(
        context.org_id, context.conversation_id,
        principal_id=context.cache_principal_id or f"user:{context.user_id}",
    )


def _turn_window(profile: "ChatProfile", configured: int | None, model_window: int | None) -> int | None:
    if not profile.private:
        return configured
    window = configured or model_window
    return profile.window(window) if window else configured


class PipesHubAgentFactory:
    """Creates an agent-loop `Agent` (+ its `AgentRuntime`) from PipesHub's
    per-request context. One instance is stateless and reusable across
    requests; all per-request state lives on the `AgentContext` passed in."""

    async def create(
        self,
        context: "AgentContext",
        llm: "BaseChatModel",
        chat_mode: str,
        *,
        query: str,
        model_name: str = "",
        session_id: str | None = None,
        model_key: str | None = None,
    ) -> tuple[Agent, AgentRuntime, "Goal", list["AskUserQuestionItemInput"]]:
        """Builds a fully-wired `Agent` plus the intent-parsed `Goal` it
        should run with. Async because every request now resolves its
        `Goal` (and, for `chatMode == "auto"`, its `LoopStrategy`) via one
        structured LLM call (`router.select_loop_and_goal`) before the
        `Agent` can be constructed.

        The 4th return value is non-empty exactly when the intent call
        decided the request is too ambiguous to run at all — the `Agent`
        is still built and returned (simpler than threading a nullable
        `Agent` through this signature; it's a cheap, side-effect-free
        object to construct), but callers MUST check this list first and
        skip `agent.run()` entirely when it's non-empty, routing to
        `clarification.emit_pre_run_clarification()` instead. See
        `stream_bridge.py`.
        """
        # Same gate `ControlPlane.start()` uses for its own transports (see
        # `resolve_opik_gate`'s docstring) — this adapter path builds its
        # own `TransportRegistry`/`AgentRuntime` directly rather than going
        # through `ControlPlane`, so nothing is inherited automatically;
        # calling the SAME shared function keeps the two from drifting.
        # `OPIK_PROJECT_NAME` is optional; Opik falls back to its default
        # project when unset, same as the legacy `OpikTracer()` call site
        # (`utils/streaming.py`).
        build_started = time.perf_counter()
        _timer = context.tool_state.get("_stage_timer")

        def _mark(stage: str) -> None:
            if _timer is not None:
                _timer.mark(stage)

        opik_active = resolve_opik_gate(True)
        opik_project_name = os.getenv("OPIK_PROJECT_NAME")
        # Enforced again at the wire because the count admitted at the source
        # was decided for whichever model owned that tool state -- a sub-agent
        # on a smaller model shares it. See `image_guard`.
        image_cap = resolve_image_policy(
            provider=context.llm_provider, is_multimodal=context.is_multimodal_llm,
        ).max_images_per_request

        output_cap = max_turn_output_chars()
        cache_settings = PromptCacheSettings.from_env()
        cache_scope = cache_scope_for(context)

        chat_profile = turn_profile(context)
        # A Private turn is shaped for its profile's window whatever the caller passed (a saved agent passes the
        # model's stored context length, uncapped).
        configured_window = _turn_window(chat_profile, context.configured_context_window, context.context_length)

        def _private(transport: "LLMTransport") -> "LLMTransport":
            # Only the fixed-tool profiles (cpu, gpu_small) take a call written as text; gpu_large's standard profile
            # runs as before.
            fixed_tools = chat_profile.private and chat_profile.tools is not None
            return with_text_tool_calls(transport, lambda: shown_record_ids(context)) if fixed_tools else transport

        def _langchain_transport() -> LangChainTransport:
            return LangChainTransport(
                llm, model_name=model_name, opik_project_name=opik_project_name, model_key=model_key,
                max_images_per_request=image_cap,
                # Stop Generation (Phase 3b): per-chunk cancellation
                # check inside `stream()`. `None` for requests that
                # never registered a `runId` — the check is then a no-op.
                cancellation_token=context.cancellation_token,
                cache_strategy=cache_strategy_for(
                    llm, model_name=model_name, settings=cache_settings, scope=cache_scope,
                ),
            )

        # Every agent of this request resolves its model from this registry, so
        # its transports are where each call's usage is counted and logged.
        usage_sink = context.usage_ledger.add
        # What each model call announces (platform events). One object for both registrations below: a request whose
        # main calls use both still opens its conversation once.
        model_calls = ModelCallRequest(
            conversation_id=context.conversation_id,
            principal_key=principal_key(context.org_id, context.cache_principal_id or f"user:{context.user_id}"),
            opening=not context.previous_conversations,
        )
        # And each call's prompt is observed for the answer's label.
        label_ledger = current_ledger()
        # The long lists the server writes into this run's answer. Not in a Private mode, which keeps only citations of
        # what the model was shown, and not where the answer is a tool call's argument.
        from app.agent_loop_lib.tools.builtin.planning.final_answer import (
            final_answer_enabled,
        )

        server_lists = (
            open_server_lists(context.tool_state) if not chat_profile.private and not final_answer_enabled() else None
        )
        transport_registry = TransportRegistry()
        # Outside usage reporting: a call an interceptor answers reaches no provider, and is reported to the usage sink
        # as its own row (the interceptor's label, the usage its response carries). With none installed
        # `with_model_call_interceptor` returns the factory it is given.
        transport_registry.register(
            "langchain",
            with_server_lists(with_ledger(with_model_call_interceptor(with_usage_reporting(traced_transport_factory(
                lambda: _private(with_output_cap(_langchain_transport(), output_cap, context_window=configured_window)),
                opik_active=opik_active,
                project_name=opik_project_name,
            ), usage_sink, model_calls=model_calls), model_fingerprint(llm, arm="langchain", model_name=model_name, output_cap=output_cap), usage_sink), label_ledger), server_lists, context.cancellation_token),
        )
        # Same model as "langchain" above, reached through the provider's own
        # SDK instead. LangChain builds an AIMessageChunk per streamed token and
        # pydantic validates each one, measured at ~9% of query-service CPU.
        # Registered rather than substituted: selection is per ModelSpec, so
        # "langchain" stays the default and this is revertible without a deploy.
        # The whole configuration comes off `llm` -- not just credentials -- so
        # both transports issue the same request; `model_key` lets this one
        # share the learned api-mode store with the LangChain path.
        #
        # Which provider is decided from `llm` rather than from the env value:
        # with several models configured, one env string cannot describe the
        # provider of whichever model this request chose. A provider with no
        # direct transport falls back to LangChain rather than failing.
        #
        # Wrapped in the same tracing factory: traced_transport_factory works on
        # any LLMTransport, only build_langchain_opik_callbacks is LangChain-
        # specific, so leaving this bare simply lost the spans.
        def _direct_or_langchain() -> "LLMTransport":
            direct = build_direct_transport(
                llm, model_name=model_name, model_key=model_key,
                cache_settings=cache_settings, cache_scope=cache_scope,
            )
            if direct is not None:
                # The direct SDK transports have no image cap and no
                # `CancellationToken` wiring of their own -- they live in
                # `agent_loop_lib` and know nothing about PipesHub's
                # per-provider image policy or Stop Generation -- so both
                # nets the LangChain mode applies inline (`max_images_per_
                # request`, `cancellation_token=` above) are wrapped around
                # them here instead. `with_cancellation` is a no-op when
                # `context.cancellation_token` is `None` (no `runId`
                # registered for this request).
                return _private(with_cancellation(
                    with_output_cap(with_image_cap(direct, image_cap), output_cap, context_window=configured_window),
                    context.cancellation_token,
                ))
            return _private(with_output_cap(_langchain_transport(), output_cap, context_window=configured_window))

        transport_registry.register(
            DIRECT_TRANSPORT,
            with_server_lists(with_ledger(with_model_call_interceptor(with_usage_reporting(traced_transport_factory(
                _direct_or_langchain,
                opik_active=opik_active,
                project_name=opik_project_name,
            ), usage_sink, model_calls=model_calls), model_fingerprint(llm, arm=DIRECT_TRANSPORT, model_name=model_name, output_cap=output_cap), usage_sink), label_ledger), server_lists, context.cancellation_token),
        )

        # Gate on the SAME resolution the legacy LangGraph path uses
        # (per-request state flag -> PIPESHUB_ENABLE_CODE_EXECUTION env ->
        # default True) rather than re-deriving an env-only check here, so
        # both paths apply identically.
        code_exec_enabled = code_execution_enabled(context.tool_state)
        code_execution = "enabled" if code_exec_enabled else "disabled"

        # `coding_sandbox` (legacy execute_python/execute_typescript) and
        # `database_sandbox` are ALWAYS skipped, regardless of
        # `code_exec_enabled`: when enabled, agent_loop_lib's own run_code
        # is registered below as the sole code-execution tool, so the model
        # never sees two competing code-execution tools; when disabled,
        # skipping `coding_sandbox` here is what actually makes
        # `PIPESHUB_ENABLE_CODE_EXECUTION` disable code execution —
        # `coding_sandbox` is `.as_internal()` (see coding_sandbox.py), so it
        # bypasses the "configured on this agent" gate in tool_loader.py and would
        # otherwise load unconditionally even with the flag off.
        # database_sandbox is dropped outright — its functionality is
        # subsumed by the coding sandbox's SQL capabilities.
        #
        # When knowledge is active, `knowledgegraph` covers both search and
        # file listing — skip the legacy `retrieval` and `knowledgehub` apps so
        # the model sees a single set of knowledge tools, not two competing
        # duplicates.  Old conversation history that mentions the retired names
        # still resolves through _tool_naming.py's INTERNAL_SEARCH_TOOL_NAMES.
        skip_apps: set[str] = {"coding_sandbox", "database_sandbox"}
        if context.has_knowledge:
            skip_apps |= {"retrieval", "knowledgehub"}
        skip_apps |= await get_chat_extension().skip_apps(context)
        _mark("f:transports")
        await decide_knowledge_graph_policy(context.tool_state)
        tool_registry = await PipesHubToolLoader().load(
            context, skip_apps=skip_apps,
        )
        _mark("f:tool_load")
        # MCP servers attached to this agent (or, for the assistant/placeholder
        # agent, every MCP instance the executing user has authenticated — see
        # `get_authenticated_mcp_servers`) — loaded right after connector
        # toolsets so their tools count toward every composition/lazy-disclosure
        # decision below exactly like any other tool. `context.mcp_servers`/
        # `mcp_server_configs` are empty for a request with no attached MCP
        # servers, so this is a cheap no-op in the common case (see
        # `MCPToolProvider.load_into`).
        #
        # Gated on `ENABLE_MCP` — belt-and-suspenders alongside `api/routes/agent.py`
        # forcing `agent_mcp_servers` empty when disabled, so MCP tools never load
        # into an agent regardless of entry point. The flag read is skipped when
        # nothing is attached (nothing to gate, and it saves a settings read on
        # every MCP-less chat).
        if not context.mcp_servers or await is_mcp_enabled(context.config_service):
            await MCPToolProvider().load_into(tool_registry, context)
        await OpenAPIToolProvider().load_into(tool_registry, context)
        # Registered unconditionally (not just when lazy disclosure ends up
        # active — see `register_lazy_tool_meta_tools`'s docstring):
        # `search_tools` provides auth-aware global discovery in eager mode
        # too. Every tool-name list assembled below has `META_TOOL_NAMES`
        # appended so all three are candidates for the grant, but
        # `list_toolsets`/`fetch_tools` are pruned back out below once
        # `tool_disclosure` is actually decided (see the `tool_disclosure
        # != "lazy"` prune near `top_level_lazy_tools`) — under eager
        # disclosure every schema is already bound, so they have nothing to
        # reveal and are not worth two extra bound schemas every turn.
        _mark("f:mcp_load")
        register_lazy_tool_meta_tools(tool_registry, context)
        # Not counted for lazy disclosure: a stub alone must not hide the agent's real tools.
        uncounted_names = _SWITCHED_TOOL_NAMES | frozenset(register_not_connected_tools(tool_registry, context))

        # Resolved ONCE per request and threaded into every surface the
        # model sees or that shapes `run_code`'s actual behavior — the
        # sandbox manager/tool, the package-policy deny message, the
        # planner's upfront-plan steering, and (via `sandbox_has_network`
        # below) the system prompt — so none of them can disagree about
        # whether the sandbox has network access this turn.
        network_enabled = sandbox_network_enabled()

        sandbox_manager = None
        if code_exec_enabled:
            _mark("f:pre_sandbox")
            try:
                sandbox_manager = await build_coding_sandbox_manager(
                    allow_network=network_enabled, ctx=context, require_healthy=True,
                )
            except SandboxUnavailableError as exc:
                # Fail closed but keep the chat: no SANDBOX_MODE (or a typo),
                # or a backend that fails its health probe (Docker unreachable),
                # means no code execution this turn, not an in-process
                # fallback and not a 500.
                code_exec_enabled = False
                code_execution = "unavailable"
                note_sandbox_unavailable(exc)
        if sandbox_manager is not None:
            register_coding_sandbox_tools(tool_registry, sandbox_manager, allow_network=network_enabled)
            # Stashed on the context (not returned from create()) so
            # stream_bridge.py's finally block can tear it down without
            # widening this method's (Agent, AgentRuntime) return contract.
            context.sandbox_manager = sandbox_manager

        # Skills subsystem, gated by two layers that must BOTH be true:
        # `skills_enabled()` is the deployment-level env kill-switch
        # (default ON); `is_skills_enabled()` is the org-level `ENABLE_SKILLS`
        # platform feature flag toggled from Labs (also default ON — see
        # skills_wiring.py's module docstring for the full rollout/ordering
        # rationale). Built and its tools registered BEFORE
        # `plan_domain_agents()` runs below so `skill_search`/`load_skill`/
        # `skill_manage`/... land in that call's registered-tool snapshot and
        # fall into the residual (never domain-claimed) top-level grant.
        skill_manager = None
        if skills_enabled() and await is_skills_enabled(context.config_service):
            _mark("f:sandbox")
            skill_manager = await build_skill_manager(
                context, transport_registry, provenance=RequestSkillProvenance(context.tool_state),
            )
            if skill_manager is not None:
                skill_manager = RequestSkillManager(skill_manager, context.tool_state, context.graph_provider)
                register_skill_tools(
                    tool_registry, skill_manager, run_skill_files=context.skill_sandbox_files,
                    code_execution=sandbox_manager is not None, writable=context.can_write_skills,
                )
                log_event(logger, "skills.enabled", level=logging.DEBUG, skills=catalog_size(skill_manager))

        _mark("f:sandbox+skills")
        artifact_store = build_artifact_store(context)
        harness_on = await is_agent_harness_on(context.config_service)
        # Today's loop cannot hold a call for approval: the flow guard refuses there (UX3). Where the agent harness is
        # off for the org the loop runs as a release without the harness, which had no flow guard (ADR-OPS-08).
        legacy_flow_guard = (await build_legacy_flow_guard(context))[0] if harness_on else None
        hooks = self._build_hooks(
            context, sandbox_manager, allow_network=network_enabled,
            artifact_store=artifact_store, tool_registry=tool_registry,
            transport_registry=transport_registry, model_name=model_name, query=query,
            harness_on=harness_on, legacy_flow_guard=legacy_flow_guard,
        )
        tool_registry.register_tool(RetrieveArtifactContentTool(store=artifact_store))
        _ = await register_schedule_tool(tool_registry, context)
        await register_dashboard_tools(tool_registry, context)
        _register_final_answer_if_enabled(tool_registry)
        if skill_manager is not None:
            register_skill_preloading(hooks, skill_manager)
        # Lazy-toolset preloading (env+threshold gated — see
        # lazy_tools_wiring.py's module docstring). Registered unconditionally
        # once the flag is on: the middleware itself no-ops for any spec that
        # ends up eager (default), so there's no harm registering it even if
        # the threshold below never actually flips anything to lazy this
        # request.
        if lazy_tools_enabled():
            register_tool_preloading(hooks)

        # Domain-agent composition, planning half (see domain_agents.py):
        # decided HERE, before loop routing, purely by claiming registered
        # tool names — no AgentSpec/AgentTool is built yet (that needs the
        # AgentRuntime, which doesn't exist until below). `composed_tool_names`
        # is only actually consumed downstream by the tool-grant block below
        # (`tool_names = [*composed_tool_names, *PLANNING_TOOL_NAMES]` for
        # `plan_execute`, `= composed_tool_names` for plain `react`/`quick`)
        # — `select_loop_and_goal`/`_build_loop` themselves ignore it now
        # that `plan_execute` plans via the `create_plan` TOOL on the SAME
        # agent spec instead of a construction-time `PlanAheadPlanner` that
        # needed steering separately (see `loops/plan_execute.py`). Still
        # computed unconditionally here since every `loop_kind` shares this
        # one call site.
        _mark("f:hooks")
        composition_plan = plan_domain_agents(tool_registry) if _composed_agents_enabled() else None
        _mark("f:compose_plan")
        composed_tool_names = (
            composition_plan.top_level_names if composition_plan is not None else tool_registry.names()
        )

        # An answer to a tool approval card carries on the turn that stopped on it.
        approval_resume = bool(context.previous_conversations) and begin_resume(context, query)
        chat_extension = get_chat_extension()
        # The reply's option ids, used only once they check against a card the history showed. The resume reads them
        # from the context, to find the card by its questions' ids rather than their wording. Text typed while the card
        # is open keeps its ids too (Node stores them, `idsMayAnswerACard`), and then reads as they say, as a durable
        # run's request does (`context._reply_as_its_ids_say`): one request gets one answer on either path.
        typed_open = is_open_card_reply(
            context.previous_conversations, query, open_card_reply=getattr(context, "open_card_reply", None),
        )
        context.card_answers = request_card_answers(
            context,
            tapped=typed_open or (
                is_ask_user_question_resume_query(query) and any_card_shown(context.previous_conversations)
            ),
        )
        if typed_open and context.card_answers:
            query = card_selections_text(context.previous_conversations, context.card_answers, query)
        resume_answers, goal_query = chat_extension.resolve_resume(query, context, approval_resume=approval_resume)
        typed_reply = is_typed_card_reply(resume_answers)
        if not resume_answers or typed_reply:
            context.card_answers = ()
        card_uuids = answer_uuids(context.card_answers)
        if context.card_answers and resume_answers:
            # The ids checked against the saved card, so they decide what was chosen: the model reads the card's own
            # labels (and any typed words), not the client's text, which may name another option.
            resume_answers = card_selections_text(context.previous_conversations, context.card_answers, resume_answers)
        if resume_answers:
            context.tool_state["ask_user_question_resume"] = resume_answers

        chat_extension.install_run_hooks(hooks, context, query=query, resume_answers=resume_answers)

        loop, goal, clarifying_questions, mode = await select_loop_and_goal(
            chat_mode=chat_mode,
            query=goal_query,
            llm=llm,
            context=context,
            tool_names=composed_tool_names,
            sandbox_has_network=network_enabled,
            opik_active=opik_active,
            opik_project_name=opik_project_name,
            transport_registry=transport_registry,
            resume=bool(resume_answers or approval_resume),
        )

        _mark("f:select_loop_and_goal")
        if resume_answers:
            # The card is answered: no new clarification, and this message's files still count.
            clarifying_questions = []
        # Stash model_name on context so ensure_fetch_full_record_available()
        # (called from attachment_resolver outside _build_hooks) and the
        # fetch-tool block cap can both reach it without the TransportRegistry.
        context.model_name = model_name

        # Per-mode composition/tool-grant, keyed off `mode` (the resolved
        # `ModeDefinition` — see `modes.py`), never off `isinstance(loop, ...)`:
        # - `loop_kind == "orchestrator"` (deep): the top-level `Agent` is a
        #   pure planner/dispatcher — it must never call connector tools
        #   directly (that's what spawned, domain-scoped sub-agents are
        #   for), so its own `tool_names` is narrowed to the four
        #   coordination tools regardless of `compose_domain_agents` (deep
        #   mode's catalog entry always has it on, but this branch would
        #   still be correct if it didn't). What DOES vary on
        #   `compose_domain_agents` for this loop kind is the SPAWN POOL:
        #   `domain_spec_factory`'s `default_tool_names` gets wired onto
        #   `runtime.spec_factory` further down, once domain agents (if
        #   any) are registered — a plain flat residual list otherwise.
        # - `loop_kind == "plan_execute"` (planExecute): the top-level
        #   `Agent` executes directly (no spawn pool) — its grant is its
        #   composed/flat tools PLUS the planning tools (`create_plan`/
        #   `critique_plan`/`verify_result`/`replan`, no `spawn_agent`)
        #   `PlanCritiqueExecuteLoop` composes over (`loops/plan_execute.py`).
        # - `mode.compose_domain_agents` (quick: off; react/planExecute:
        #   on): the top-level grant is either the composed names computed
        #   above or, when composition is off for this mode (or globally
        #   via the kill-switch), the full flat registry.
        spec_factory = None
        if mode.loop_kind == "orchestrator":
            register_coordination_tools(tool_registry)
            install_phase_gate(hooks)
            tool_names = list(COORDINATION_TOOL_NAMES)
        elif mode.loop_kind == "plan_execute":
            register_planning_tools(tool_registry)
            # `composed_tool_names` was snapshotted BEFORE this call — the
            # planning tools just registered above are never IN it, so they
            # must be added back explicitly rather than relying on
            # `tool_registry.names()` (which would also silently include
            # anything domain composition claimed away from the top level).
            tool_names = (
                [*composed_tool_names, *PLANNING_TOOL_NAMES]
                if mode.compose_domain_agents and composition_plan is not None
                else tool_registry.names()
            )
        elif mode.compose_domain_agents and composition_plan is not None:
            tool_names = composed_tool_names
        else:
            tool_names = tool_registry.names()

        # `tool_registry.names()` already includes them (registered above),
        # but the curated lists (composed/planning tools) do not — append
        # here so all three are CANDIDATES for the grant regardless of
        # `tool_disclosure` (`tool_schemas_for_turn` binds exactly
        # `spec.tool_names`, so a name has to be in this list to ever be
        # bound at all). `list_toolsets`/`fetch_tools` get pruned back out
        # below once `tool_disclosure` is actually decided, if it's eager —
        # see the prune near `top_level_lazy_tools`. EXCEPT deep mode's
        # orchestrator: its own grant must stay exactly the four
        # coordination tools (see `lazy_tools_wiring.py`'s module
        # docstring — deep mode is out of scope for this pass; its spawn
        # pool, not its own grant, is where a large tool catalog lives).
        if mode.loop_kind != "orchestrator":
            for meta_name in META_TOOL_NAMES:
                if meta_name not in tool_names:
                    tool_names.append(meta_name)


        _mark("f:attachments")
        runtime = AgentRuntime(
            transport_registry=transport_registry,
            tool_registry=tool_registry,
            hooks=hooks,
            event_emitter=self._build_event_emitter(context),
            spec_factory=spec_factory,
            opik_enabled=opik_active,
            opik_project_name=opik_project_name,
            skills=skill_manager,
            summarizer=PipesHubToolSummarizer(),
            # Stop Generation (Phase 3a): `None` for callers that never
            # registered a `runId` (background/test runs) — `Agent.__init__`
            # only installs the `check_not_cancelled` PRE_TURN guard (and
            # `step()`'s per-tool-call check) when this is set, so those
            # callers are unaffected.
            cancellation_token=context.cancellation_token,
            checkpoint_store=context.durable_checkpoint_store,
            invocation_journal=context.durable_checkpoint_store,
            piece_interval_s=PIECE_INTERVAL_S,
        )
        if skill_manager is not None:
            # `hooks` here is the SAME HookRegistry instance now held by
            # `runtime.hooks` — appending the learning-loop middleware post
            # construction is equivalent to having registered it earlier;
            # it just needs `runtime` itself for `run_child()`, which
            # doesn't exist until this line.
            register_skill_learning(
                hooks, skill_manager, runtime, provider=_transport_provider(), model_name=model_name,
                context_window=configured_window, conversation_id=context.conversation_id,
                agent_key=context.agent_key, context=context,
            )

        # Domain-agent composition, registration half: now that the
        # AgentRuntime exists, actually build each claimed domain's child
        # AgentSpec and register it as an AgentTool on the shared registry.
        # Runs for `loop_kind == "orchestrator"` too now (deep mode always
        # composes — see `modes.py`): the names built there don't replace
        # the orchestrator's OWN `tool_names` (still just the four
        # coordination tools, set above) — they become `spawn_agent`'s
        # SPAWN POOL instead, wired onto `runtime.spec_factory` below.
        # `composition_plan.registered_names` was snapshotted BEFORE
        # `register_coordination_tools()` ran (composed above `select_
        # loop_and_goal`, when `mode` wasn't known yet), so `composed_names`
        # here never contains a coordination-tool name to filter out.
        # Whether `run_code` ends up reachable ONLY through `coding_agent`'s
        # `AgentTool` (built with `share_parent_results=True` — see
        # `domain_agents.py`) rather than granted directly to a flat,
        # non-delegated agent. This is exactly the condition under which
        # `PARENT_RESULTS_INPUT_PATH` staging can ever actually happen (see
        # `CodingSandboxTool.set_advertise_parent_results`'s docstring) —
        # False here covers quick mode (`compose_domain_agents=False`), the
        # `PIPESHUB_USE_COMPOSED_AGENTS` kill-switch, and a request where
        # `coding_agent` claimed nothing (code execution disabled).
        # Declarative essential set (see `@Toolset(essential=...)`/
        # `ToolsetBuilder.as_essential()`): whichever loaded toolset group
        # names `PipesHubToolLoader` marked essential this request (e.g.
        # "retrieval"/"knowledgehub" only when knowledge is attached,
        # "artifacts") plus `"skills"` when wired — the single source of
        # truth for `pinned_toolsets` below AND for what `group_connector_
        # toolsets` must never nest under `CONNECTORS_PARENT`. Computed
        # once, before any lazy-tools decision, so both the domain and
        # top-level deciders exclude the same set.
        essential_toolset_names = list(context.essential_toolset_names)
        if skill_manager is not None:
            essential_toolset_names = ["skills", *essential_toolset_names]

        run_code_delegated_to_coding_agent = False
        if composition_plan is not None and mode.compose_domain_agents:
            flat_count = len(tool_registry.names())
            domain_lazy_tools = make_lazy_tools_decider(
                apply=lazy_tools_enabled() and lazy_tools_scope() in ("domain", "both"),
                essential_names=frozenset(essential_toolset_names),
                context=context,
                uncounted_names=uncounted_names,
            )
            composed_names = register_domain_agents(
                composition_plan, tool_registry, runtime, context,
                provider=_transport_provider(), model_name=model_name, context_window=configured_window,
                lazy_tools=domain_lazy_tools,
                shared_tool_names=(
                    (DOMAIN_SHARED_SKILL_TOOL_NAMES if skill_manager is not None else frozenset())
                    | _DOMAIN_SHARED_NAV_TOOL_NAMES
                ),
                code_tool_names=_DOMAIN_SHARED_CODE_TOOL_NAMES,
                entity_tool_names=frozenset(
                    _initial_entity_tool_grant(list(_DOMAIN_SHARED_ENTITY_TOOL_NAMES), context)
                ),
            )
            run_code_delegated_to_coding_agent = "coding_agent" in composed_names
            log_event(logger, "agent.composed", level=logging.DEBUG, flat_tools=flat_count, composed_tools=len(composed_names))
            if mode.loop_kind == "orchestrator":
                runtime.spec_factory = domain_spec_factory(
                    provider=_transport_provider(), model_name=model_name,
                    default_tool_names=_initial_entity_tool_grant(composed_names, context),
                    context=context, context_window=configured_window,
                    grant=lambda names: with_member_lookup(session_tool_grant(names, context, tool_registry), tool_registry),
                )
            elif mode.loop_kind == "plan_execute":
                # `composition_plan` was snapshotted by `plan_domain_agents()`
                # BEFORE `register_planning_tools()` ran above, so its
                # residual-tool bookkeeping (`plan.registered_names`,
                # `domain_agents.py::register_domain_agents`) never saw the
                # four planning tools — `composed_names` here would silently
                # drop them without this explicit append, same reason the
                # interim `tool_names` computed further up needed it too.
                tool_names = [*composed_names, *PLANNING_TOOL_NAMES]
            else:
                tool_names = composed_names
        elif mode.loop_kind == "orchestrator":
            # Kill-switch off (or nothing to compose) — deep mode's spawn
            # pool falls back to the flat, uncomposed residual, same as
            # this feature's pre-existing behavior.
            runtime.spec_factory = domain_spec_factory(
                provider=_transport_provider(), model_name=model_name,
                default_tool_names=_initial_entity_tool_grant(
                    [n for n in tool_registry.names() if n not in COORDINATION_TOOL_NAMES],
                    context,
                ),
                context=context, context_window=configured_window,
                grant=lambda names: with_member_lookup(session_tool_grant(names, context, tool_registry), tool_registry),
            )

        # `run_code`'s own description (see `CodingSandboxTool.description`)
        # must agree with `run_code_delegated_to_coding_agent` computed
        # above — set AFTER composition is fully decided, on the one
        # instance already registered onto this request's `tool_registry`
        # (registration happened earlier, before mode/composition were
        # known — see `set_advertise_parent_results`'s docstring for why
        # this can't be a constructor-time decision instead).
        if code_exec_enabled and tool_registry.has("run_code"):
            coding_sandbox_tool = tool_registry.resolve_by_name("run_code")
            if isinstance(coding_sandbox_tool, CodingSandboxTool):
                coding_sandbox_tool.set_advertise_parent_results(run_code_delegated_to_coding_agent)
                # Same false-instruction bug the prompt-side fix addresses,
                # at the source: name only the web tool(s) actually reachable
                # by whichever agent ends up with `run_code` bound — the flat
                # pair when granted directly, `web_agent` when composed (only
                # ever nested onto `coding_agent` when it was itself claimed —
                # see `domain_agents.py`'s `delegate_names` filter), or none.
                from app.modules.agents.context.tool_names import granted, granted_any
                _web_agent = granted("web_agent", tool_names)
                if _web_agent:
                    web_tool_names: tuple[str, ...] = (_web_agent,)
                else:
                    web_tool_names = granted_any(["web_search", "fetch_url"], tool_names)
                coding_sandbox_tool.set_web_tool_names(web_tool_names)

        prompt_builder = PipesHubPromptBuilder(context)

        # Top-level lazy disclosure (env+threshold+scope gated — see
        # lazy_tools_wiring.py). Deliberately excludes `loop_kind ==
        # "orchestrator"`: that spec's own grant is always just the four
        # coordination tools (never large — see that module's docstring for
        # why deep mode's actual big pool, the spawn-pool default, is out of
        # scope for this pass). No-op (returns `tool_names` unchanged,
        # `tool_disclosure="eager"`) whenever the flag is off, this scope
        # wasn't selected, or `tool_names` doesn't exceed the threshold.
        top_level_lazy_tools = make_lazy_tools_planner(
            apply=(
                lazy_tools_enabled()
                and mode.loop_kind != "orchestrator"
                and lazy_tools_scope() in ("top_level", "both")
            ),
            essential_names=frozenset(essential_toolset_names),
            context=context,
            uncounted_names=uncounted_names,
        )
        tool_names, tool_disclosure, on_demand_pins = top_level_lazy_tools(tool_registry, tool_names)
        # `list_toolsets`/`fetch_tools` were appended unconditionally above
        # (before this decision existed) so they'd be available to append
        # again — a no-op — if disclosure went lazy. If it didn't, they have
        # nothing to reveal (see `_render_toolset_overview`'s prompt-side
        # gating in `agent_loop_lib/agent/prompt.py`, which now stays silent
        # about them in eager mode too) but were still being bound as two
        # extra schemas on every turn regardless. Prune them from the final
        # eager-mode grant; `search_tools` stays — it's the one meta-tool
        # that does real work in eager mode (auth-aware global discovery,
        # including now the MCP `mcp_unavailable` hits from step 5).
        if tool_disclosure != "lazy":
            tool_names = [n for n in tool_names if n not in LAZY_ONLY_TOOL_NAMES]
        # Every toolset group `group_connector_toolsets` was told to leave
        # alone (skills, plus whichever internal toolsets loaded with
        # `essential=True` metadata this request — see
        # `essential_toolset_names` above) stays pinned back to essential
        # via `AgentSpec.pinned_toolsets`, so `initial_visible_tools()`
        # (`all_names - grouped + pinned`) includes them regardless of
        # whatever else got grouped under lazy disclosure this request. A
        # skill/knowledge-search/artifact need needs to be visible BEFORE
        # the model commits to an approach, not discovered after a
        # `fetch_tools` round trip — same reasoning `ControlPlane.start()`
        # already applies for skills (see `control_plane.py`'s "skills"
        # auto-pin), generalized here to every declared-essential toolset.
        # A grant lazy only for an on-demand toolset (ADR-SCH-03 D8) keeps every other group it holds listed.
        pinned_toolsets = [*essential_toolset_names, *on_demand_pins] if tool_disclosure == "lazy" else []
        if tool_disclosure == "lazy":
            grouped = sorted(g.name for g in tool_registry.children_of(CONNECTORS_PARENT))
        else:
            grouped = []

        tool_names = session_tool_grant(tool_names, context, tool_registry)
        from app import edition_services

        tool_names = edition_services.extend_tool_grant(tool_names, context, tool_registry)
        if chat_profile.tools is not None:
            # The fixed profiles' tools are the knowledge tools: with internal search off they grant none, whatever
            # else registered a fetch (an attachment's session grant).
            profile_tools = chat_profile.tools if context.has_knowledge else ()
            tool_names = grant_profile_tools(tool_registry, profile_tools, compact_schemas=chat_profile.compact)
            tool_disclosure, pinned_toolsets = "eager", []
            if not tool_names:
                # None of the profile's tools is on this request (internal search off): no tools at all. The kernel
                # reads an empty grant as "every registered tool", so what was loaded is withdrawn.
                for name in tool_registry.names():
                    tool_registry.withdraw(name)
        if chat_profile.compact:
            prompt_builder = CompactPromptBuilder(
                context.custom_instructions, context.project_instructions, context.response_language,
            )

        spec = AgentSpec(
            name="pipeshub-agent",
            system_prompt=prompt_builder,
            tool_names=tool_names,
            tool_disclosure=tool_disclosure,
            pinned_toolsets=pinned_toolsets,
            model=ModelSpec(
                provider=_transport_provider(), model=model_name, context_window=configured_window,
                # A Private mode's window is its prompt cap plus its answer (`ChatProfile.window`): keep exactly the
                # answer's share, so the messages get the prompt cap less the system prompt and tools.
                reserved_output_tokens=chat_profile.budget.max_output_tokens if chat_profile.private else None,
            ),
            loop=loop,
            max_turns=_max_turns(context.deep_research),
        )
        # Let `hooks/citations.py` grant `dynamic_fetch_full_record` to this
        # spec too once any nested search populates it — see
        # `AgentContext.root_agent_spec`'s docstring.
        context.root_agent_spec = spec

        # Stop Generation (Phase 3a): `context.run_id`, when already set by
        # `stream_bridge.py` from the client-supplied `runId`,
        # becomes the root run's OWN `RunContext.run_id` — so every AG-UI
        # frame this run emits already carries the id the client used to
        # register the cancel-able run, with no separate mapping to keep
        # in sync. A durable harness run pins its own run id instead, since
        # checkpoints and the invocation journal are keyed on it. `None`
        # (callers that never set one) falls through to `Agent.__init__`'s
        # own `RunContext` default (a fresh uuid4).
        agent = Agent(
            spec,
            runtime,
            session_id=session_id,
            run_id=context.durable_run_id or context.run_id,
        )
        # `AGUIFormatter` (direct EventSink writers — see protocol/formatter.py)
        # has no Agent/RunContext reference of its own; stash the top-level
        # run_id here, the one place both `context` and the freshly-built
        # `agent` are in scope.
        context.run_id = agent.run_ctx.run_id

        _mark("f:runtime+compose")
        message_budget = _message_budget_tokens(spec, runtime, goal)
        if chat_profile.private:
            context.tool_state[MESSAGE_BUDGET_STATE_KEY] = message_budget
        if not clarifying_questions:
            await _attach_current_files(goal, context, runtime, message_budget)
            _mark("f:current_attachments")

        # The fixed-tool profiles replay questions and answers only; gpu_large's standard profile keeps the replay of
        # prior tool calls and results.
        if context.previous_conversations and chat_profile.private and chat_profile.tools is not None:
            await seed_private_history(agent, context, chat_profile)
            _mark("f:seed_history")
            hold_history(context, agent)
        elif context.previous_conversations:
            await self._seed_conversation_history(
                agent, context.previous_conversations, context, message_budget_tokens=message_budget,
            )
            _mark("f:seed_history")
            hold_history(context, agent)

        if resume_answers:
            # The turn that asked, as the model had it (its history copy has only result summaries).
            await parked_turn.restore_question(context, agent.context)
            # A resumed run adds no goal message (`_skip_start`), so files sent with the reply ride on it.
            await inject_ask_user_question_resume(
                agent, resume_answers, typed=typed_reply, files=goal.attachment_text,
                question_uuids=card_uuids or None,
            )

        # The turn's one wiring line: counts and enums only (docs/logging.md, "Agent wiring").
        log_event(
            logger, "agent.build.end", mode=mode.name, loop=loop.name if hasattr(loop, "name") else type(loop).__name__,
            tools=len(tool_names), tools_registered=len(tool_registry.names()),
            toolsets_failed=len(context.toolset_load_failures), tool_disclosure=tool_disclosure,
            toolsets_grouped=len(grouped), toolsets_pinned=len(pinned_toolsets),
            domain_agents=len(composition_plan.agent_names) if composition_plan is not None and mode.compose_domain_agents else 0,
            code_execution=code_execution, sandbox_network=network_enabled, has_knowledge=bool(context.has_knowledge),
            skills=catalog_size(skill_manager) if skill_manager is not None else None,
            duration_ms=round((time.perf_counter() - build_started) * 1000),
        )
        return agent, runtime, goal, clarifying_questions

    @staticmethod
    def _build_event_emitter(context: "AgentContext") -> Any:  # noqa: ANN401
        """`AGUIEventEmitter` composed with a `TranscriptCollector` (see
        that module's docstring for why it has to be wired at this same
        `EventEmitter` layer rather than downstream of it) when this
        request negotiated the `agui` protocol, `SSEEventEmitter` (today's
        behavior, byte-for-byte unchanged) otherwise — including every
        request that never set `context.protocol` at all. `None` when
        there's no streaming client for this call (background/test runs),
        same as before this method existed."""
        if context.event_sink is None:
            return None
        if context.protocol == "agui":
            emitter = AGUIEventEmitter(
                context.event_sink, thread_id=context.conversation_id or "",
                text_filter=lambda text, final: private_stream_text(context, text, final=final),
                read_so_far=lambda: sources_read_of_state(context.tool_state),
            )
            collector = TranscriptCollector(ref_to_url=context.citation_ref_to_url)
            context.transcript_collector = collector
            return CompositeEmitter([emitter, collector])
        return SSEEventEmitter(context.event_sink)

    @staticmethod
    def _build_hooks(
        context: "AgentContext", sandbox_manager: Any = None, *, allow_network: bool = False,  # noqa: ANN401
        artifact_store: Any = None, tool_registry: Any = None,  # noqa: ANN401
        transport_registry: Any = None, model_name: str = "", query: str = "",  # noqa: ANN401
        error_tracker: ToolErrorTracker | None = None,
        repeated_reads: RepeatedReadGuard | None = None,
        reduce_history: bool = True,
        harness_on: bool = True,
        legacy_flow_guard: Middleware[ToolCallContext] | None = None,
    ) -> HookRegistry:
        """Phase 5's hooks, wired onto a fresh `HookRegistry` (never a
        shared/global one — see that phase's hook docstrings for why
        per-request instances matter for `ToolErrorTracker`/`CitationCollector`
        state isolation across concurrent requests). `query` is the message
        the run answers.

        `error_tracker` and `repeated_reads`, when given, are the ones the hooks
        use (a durable run rebuilds their state from the journal); fresh ones otherwise.
        `reduce_history=False` leaves out the shapers that cut history (L2-L8): a durable
        run reduces it only through its journaled ladder (`app/harness/assembly/hooks.py`).
        `harness_on=False` (the org's harness off, ADR-OPS-08) streams what a release without the harness streamed:
        no context-compacted row and the provider wait as the plain ``status`` frame.
        `legacy_flow_guard`: today's loop's flow guard (``build_legacy_flow_guard``), registered just before the
        approval gate."""
        hooks = HookRegistry()
        # First, so every call that reaches the executor is tagged for the
        # answer's label, refused ones included.
        install_label_hooks(hooks, current_ledger())
        # Next, so no later middleware (the artifact store among them) keeps a source name the run may not give.
        unnamed_sources = keep_unnamed_sources_out(context)
        if unnamed_sources is not None:
            hooks.on(HookEvent.POST_TOOL_USE).use(unnamed_sources)

        # --- POST_TOOL_USE: artifact registration (Phase 1 of two-phase compaction) ---
        # Large tool results (>2K tokens) are persisted in the artifact store
        # and annotated with ToolMessageMeta.  Full content stays for the
        # current turn; PRE_MODEL shapers below compact it on later turns.
        if artifact_store is not None:
            def _resolve_schema(tool_name: str):  # noqa: ANN202
                if tool_registry is None:
                    return None
                try:
                    tool = tool_registry.resolve_by_name(tool_name)
                    return getattr(tool, "result_schema", None)
                except Exception:
                    return None

            hooks.on(HookEvent.POST_TOOL_USE).use(
                shape_artifact_registration(
                    store=artifact_store,
                    resolve_schema=_resolve_schema,
                    threshold_tokens=4_000,
                )
            )

        # --- PRE_MODEL context-shaping pipeline ---
        # One ordered definition shared with ControlPlane.start()
        # (context/pipeline.py); this profile is what chat changes. L0 puts
        # image attachments on a copy of the current request (no-op when
        # context.attachment_image_blocks is empty — deferred check).
        profile = _chat_context_profile(
            context, transport_registry, model_name, reduce_history=reduce_history, harness_on=harness_on,
        )
        for layer in build_context_pipeline(profile):
            hooks.on(HookEvent.PRE_MODEL).use(layer)

        # Registered first, so outside the retry: it counts a call only once every retry failed.
        hooks.wrapper(HookEvent.PRE_MODEL_CALL).use(provider_failures(
            getattr(context, "org_id", ""), getattr(context, "llm_provider", ""), getattr(context, "config_service", None),
        ))

        # LLM transport retry (429/5xx/network) with SSE "retrying..." status
        # feedback — see retry_with_status.py's docstring for why this lives
        # here instead of agent_loop_lib's own RetryHook (which ControlPlane
        # wires by default but this adapter path never goes through).
        hooks.wrapper(HookEvent.PRE_MODEL_CALL).use(retry_with_status(
            context.event_sink,
            **({"wait_frames": lambda retry_at, message: context.formatter.provider_wait(
                context, retry_at=retry_at, message=message,
            )} if harness_on else {}),
        ))

        error_tracker = error_tracker or ToolErrorTracker()
        hooks.on(HookEvent.PRE_TOOL_USE).use(error_tracker.pre_tool_use)
        hooks.on(HookEvent.POST_TOOL_USE).use(error_tracker.post_tool_use)
        # Successful repeats aren't failures: without this an identical MCP read can fill every turn.
        repeated_reads = repeated_reads or RepeatedReadGuard(context)
        hooks.on(HookEvent.PRE_TOOL_USE).use(repeated_reads.pre_tool_use)
        hooks.on(HookEvent.POST_TOOL_USE).use(repeated_reads.post_tool_use)

        collector = CitationCollector(context)
        hooks.on(HookEvent.POST_TOOL_USE).use(citation_tracking(context, collector))
        hooks.on(HookEvent.POST_TOOL_USE).use(progressive_entity_tools(context))
        hooks.on(HookEvent.POST_TOOL_USE).use(code_graph_unlock_after_tools(context))
        # hooks.on(HookEvent.POST_TOOL_USE).use(repo_instructions_after_tools(context))

        hooks.on(HookEvent.PRE_TOOL_USE).use(stash_tool_call_metadata)
        hooks.on(HookEvent.POST_TOOL_USE).use(result_accumulation(context))
        if context.include_retrieval_context:
            # Opt-in: diffs the retrieval accumulators after every tool call
            # and streams only what is new. Off by default, so a normal
            # request pays nothing for it.
            hooks.on(HookEvent.POST_TOOL_USE).use(retrieval_context_emission(context))

        hooks.on(HookEvent.PRE_TOOL_USE).use(ask_user_question_gate(context))
        hooks.on(HookEvent.POST_TOOL_USE).use(ask_user_question_sse(context))
        get_chat_extension().install_tool_result_hooks(hooks, context)

        # Answers an approval card: settles the stopped call before the loop starts.
        hooks.on(HookEvent.PRE_AGENT).use(resume_parked_call(context))
        hooks.on(HookEvent.PRE_AGENT).use(selected_nodes_prompt(context))
        hooks.on(HookEvent.PRE_AGENT).use(period_summary_hint(context))
        hooks.on(HookEvent.PRE_TURN).use(attachment_rehydration(context))
        hooks.on(HookEvent.PRE_TURN).use(artifact_context_reminder(context))
        hooks.on(HookEvent.PRE_TURN).use(seed_visible_tools_from_history(context))
        hooks.on(HookEvent.PRE_TURN).use(code_graph_unlock_on_turn(context))
        # hooks.on(HookEvent.PRE_TURN).use(repo_instructions_on_turn(context))
        # After visibility mutations — prompt builder reads bound_tool_names.
        hooks.on(HookEvent.PRE_TURN).use(sync_visible_tools_for_prompt(context))

        # Recovers from replies that end the run with no answer: empty, or only "I am searching ...".
        hooks.on(HookEvent.POST_MODEL).use(completion_gate(context))
        from app import edition_services

        edition_services.register_extra_agent_hooks(hooks, context)
        # Last: a reply the gates above already sent back is not checked for a text question.
        hooks.on(HookEvent.POST_MODEL).use(ask_in_text_recovery(context))

        # This adapter path builds its own HookRegistry directly (never
        # goes through ControlPlane.start()), so the coding_sandbox_safety
        # auto-add there does not apply — it, and the artifact/package-policy
        # bridge hooks, must be wired explicitly here.
        if sandbox_manager is not None:
            register_coding_sandbox_hooks(
                hooks, context, sandbox_manager,
                allow_network=allow_network, artifact_store=artifact_store,
            )

        get_chat_extension().install_egress_hooks(hooks, context, query=query)
        if legacy_flow_guard is not None:
            hooks.on(HookEvent.PRE_TOOL_USE).use(legacy_flow_guard)
        # Per-tool approvals. Last, so no later middleware can still deny a call it leaves
        # waiting for a person (the card would show for a call that was refused anyway).
        hooks.on(HookEvent.PRE_TOOL_USE).use(approval_gate(context))

        return hooks

    @staticmethod
    async def _seed_conversation_history(
        agent: Agent,
        previous_conversations: list[dict[str, Any]],
        context: "AgentContext",
        *,
        message_budget_tokens: int | None = None,
    ) -> int:
        """Loads prior turns into the agent's `ContextManager` so the model
        sees them as ordinary conversation history on turn 0 (see
        `history_messages`). Returns the estimated tokens replayed."""
        from app.agent_loop_lib.context.manager import ContextManager
        from app.agent_loop_lib.core.tokens import count_tokens

        ctx = ContextManager()
        history = await history_messages(
            previous_conversations, context, message_budget_tokens=message_budget_tokens,
        )
        for message in history:
            await ctx.add(message)
        agent.seed_context(ctx)
        return count_tokens(history)


def _message_budget_tokens(spec: AgentSpec, runtime: AgentRuntime, goal: Any) -> int:  # noqa: ANN401
    """The message budget the run's model calls will have, as far as it is
    known before the run: the model's window less the system prompt and the
    granted tools' schemas (`Agent.step` derives it the same way per call).
    Every granted tool is counted, so a lazily disclosed set errs small."""
    from app.agent_loop_lib.agent.prompt import build_system_prompt
    from app.agent_loop_lib.context.base import ContextBudget
    from app.agent_loop_lib.core.tokens import count_schema_tokens, count_text_tokens

    registry = runtime.tool_registry
    schemas = registry.schemas(spec.tool_names or None) if registry is not None else []
    prompt_tokens = count_text_tokens(build_system_prompt(spec, runtime, goal)) + count_schema_tokens(schemas)
    return ContextBudget.for_model(
        spec.model.model, context_window=spec.model.context_window, reserved_prompt_tokens=prompt_tokens,
        reserved_output_tokens=spec.model.reserved_output_tokens,
    ).effective_max_tokens


async def _attach_current_files(
    goal: Any,  # noqa: ANN401
    context: "AgentContext",
    runtime: AgentRuntime,
    message_budget_tokens: int,
) -> None:
    """Renders this turn's attachments into the current request within their
    share of the budget. One cut short names `knowledgegraph__fetch_record`,
    so the tool is granted for the run."""
    from app.agent_loop_lib.core.tokens import count_text_tokens
    from app.agents.agent_loop.history_window import current_attachment_chars

    words = goal.user_message if goal.user_message is not None else goal.description
    outcomes: list[Any] = []
    attachment_text, image_blocks = await resolve_attachments_for_goal(
        context, logger,
        max_chars=current_attachment_chars(message_budget_tokens, count_text_tokens(words)),
        outcomes=outcomes,
    )
    if attachment_text:
        goal.attachment_text = (
            f"{attachment_text}"
            "\n\nWhen citing facts from attached documents, use the "
            "Citation ID as a markdown link, e.g. [source](ref2). "
            "Do NOT use record URLs or block indices as citation links."
        )
        goal.description = f"{goal.description}\n\n{goal.attachment_text}"
    if image_blocks:
        context.attachment_image_blocks = image_blocks
    if any(not outcome.complete for outcome in outcomes):
        from app.agents.agent_loop.hooks.citations import (
            ensure_fetch_full_record_available,
        )

        ensure_fetch_full_record_available(context, registry=runtime.tool_registry)


class _HistoryAttachments:
    """Earlier turns' attachments, rendered once per seeding within one
    character budget and put on the replayed question they came with."""

    def __init__(self, context: "AgentContext", render_budget: Any) -> None:  # noqa: ANN401
        state = context.tool_state
        if state.get("citation_ref_mapper") is None:
            from app.utils.chat_helpers import CitationRefMapper

            state["citation_ref_mapper"] = CitationRefMapper()
        vrmap = state.get("virtual_record_id_to_result")
        if not isinstance(vrmap, dict):
            vrmap = {}
        state["virtual_record_id_to_result"] = vrmap
        from app.utils.chat_helpers import ImageBudget

        state.setdefault("image_budget", ImageBudget())
        self._context = context
        self._budget = render_budget
        self._rendered: dict[int, tuple[str, list[dict[str, Any]], list[Any]]] = {}
        self.named = 0

    async def render(self, index: int, exchange: list[dict[str, Any]]) -> None:
        context = self._context
        question = exchange[0]
        attachments = question.get("attachments") or []
        if question.get("role") != "user_query" or not attachments or not context.blob_store:
            return
        from app.utils.image_admission import admission_from_state
        from app.utils.record_access import attachment_reader_id

        state = context.tool_state
        outcomes: list[Any] = []
        text, image_blocks = await resolve_history_attachments(
            attachments, context.blob_store, context.org_id, state["citation_ref_mapper"],
            state["virtual_record_id_to_result"],
            is_multimodal_llm=context.is_multimodal_llm,
            image_budget=state["image_budget"],
            image_admission=admission_from_state(state),
            user_id=attachment_reader_id(context.user_id, context.user_info),
            graph_provider=context.graph_provider,
            is_service_account=context.is_service_account,
            render_budget=self._budget,
            outcomes=outcomes,
            conversation_id=context.conversation_id,
            acl_version=context.acl_version,
        )
        self._rendered[index] = (text, image_blocks, outcomes)

    def tokens(self, index: int) -> int:
        from app.agent_loop_lib.core.tokens import count_image_tokens, count_text_tokens
        from app.utils.chat_helpers import image_dict_to_part

        text, image_blocks, _ = self._rendered.get(index, ("", [], []))
        parts = [part for block in image_blocks if (part := image_dict_to_part(block)) is not None]
        return count_text_tokens(_attached_documents(text)) + sum(count_image_tokens(part) for part in parts)

    def chars_rendered(self, whole: frozenset[int]) -> int:
        return sum(len(self._rendered[i][0]) for i in whole if i in self._rendered)

    def truncated(self, whole: frozenset[int]) -> int:
        return sum(
            1 for i in whole if i in self._rendered for outcome in self._rendered[i][2] if not outcome.complete
        )

    def attach(self, message: UserMessage, index: int, turn: dict[str, Any], *, whole: bool) -> None:
        """Puts the rendered attachments of exchange `index` on its replayed
        question, or, for a reduced exchange, names them."""
        if not whole:
            names = [str(a.get("recordName") or "a file") for a in turn.get("attachments") or [] if isinstance(a, dict)]
            message.content = f"{message.content}\n\n{attachment_stub(names)}"
            self.named += len(names)
            return
        if index not in self._rendered:
            return
        text, image_blocks, _ = self._rendered[index]
        if text:
            message.content = f"{message.content}{_attached_documents(text)}"
        if image_blocks and self._context.is_multimodal_llm:
            _inject_images_into_message(message, image_blocks)
        elif image_blocks:
            names = [
                a.get("recordName", "image")
                for a in turn.get("attachments") or []
                if (a.get("mimeType") or "").lower().startswith("image/")
            ]
            message.content = f"{message.content}\n\n" + "\n".join(f"[Image attached: {n}]" for n in names)


def _attached_documents(text: str) -> str:
    if not text:
        return ""
    return (
        f"\n\nAttached documents:\n{text}"
        "\n\nWhen citing facts from these documents, use the "
        "Citation ID as a markdown link, e.g. [source](ref2). "
        "Do NOT use record URLs or block indices as citation links."
    )


def _opens_an_exchange(turn: dict[str, Any]) -> bool:
    """A question the person asked: not an answer to a card or an approval."""
    return _opens_a_new_question(turn) and not is_tool_approval_resume_query(str(turn.get("content") or ""))


async def history_messages(
    previous_conversations: list[dict[str, Any]],
    context: "AgentContext",
    *,
    message_budget_tokens: int | None = None,
) -> list[Message]:
    """Prior turns as the messages the model sees before this request's goal —
    the agent-loop equivalent of `nodes.py::_build_conversation_messages`. A
    durable run renders the history it imported with this same function.

    What is replayed fits the history share of `message_budget_tokens`
    (`history_window.py`): the newest exchanges whole, older ones reduced
    to question, answer opening and tool names, the oldest left out with a
    note saying how many. Document attachments of exchanges kept whole are
    rendered from blob storage within the history's attachment share;
    others are named with how to read them. ``virtual_record_id_to_result``
    and ``citation_ref_mapper`` are populated as a side-effect so
    ``dynamic_fetch_full_record`` remains available.

    `message_budget_tokens` is the budget the run's model calls will have;
    without it the model's window alone sizes it.
    """
    from app.agent_loop_lib.core.tokens import count_tokens
    from app.utils.render_budget import RenderBudget

    if message_budget_tokens is None:
        message_budget_tokens = default_message_budget(context)
    history_tokens = share_tokens(message_budget_tokens, HISTORY_SHARE)
    exchanges = split_exchanges(previous_conversations, _opens_an_exchange)

    attachments = _HistoryAttachments(context, RenderBudget(max_chars=earlier_attachment_chars(history_tokens)))
    # Newest first, and only as far back as exchanges could still be kept
    # whole: when the share runs out it is the oldest files that are named,
    # and an exchange that will be reduced costs no blob read or image slot.
    spent = 0
    for index in range(len(exchanges) - 1, -1, -1):
        spent += exchange_tokens(exchanges[index])
        if spent > history_tokens:
            break
        await attachments.render(index, exchanges[index])
        spent += attachments.tokens(index)
    plan = plan_history(exchanges, history_tokens, [attachments.tokens(i) for i in range(len(exchanges))])

    renderer = get_chat_extension().history_renderer(context)
    history: list[Message] = []
    if plan.omitted:
        history.append(UserMessage(content=omitted_note(plan.omitted), injected=True))
    tool_results_at: dict[str, int] = {}
    after_answer = False
    # Who asked for the newest reply (`askedByRef`): an approval answer folds only into its own person's turn.
    last_reply_by: Any = None
    unanswered = 0
    # Tracked by row rather than read off the last message: a room's notes, quotes and shared
    # answers replay as user messages too, and none of them is a question left without an answer.
    question_open = False
    for index in plan.kept:
        whole = index in plan.whole
        for position, turn in enumerate(exchanges[index] if whole else reduce_exchange(exchanges[index])):
            if turn.get("role") == "user_query" and is_tool_approval_resume_query(str(turn.get("content") or "")):
                after_answer = True
                if last_reply_by == turn.get("authorRef"):
                    _drop_closing_text(history)
                    continue
                # Someone else wrote after the turn it answers: their rows stay, the turn's closing words go
                # where they are (`_append_turn`), and this answer is the person's words between their rows and
                # the reply that carries the turn on.
            messages = _convert_conversation_turn(turn, renderer=renderer)
            if messages and _opens_a_new_question(turn) and question_open:
                history.append(AssistantMessage(content=UNANSWERED_ANSWER))
                unanswered += 1
            if turn.get("role") == "user_query" and messages and turn.get("attachments"):
                attachments.attach(messages[0], index, turn, whole=whole and position == 0)
            _append_turn(history, messages, tool_results_at, fold=after_answer and turn.get("role") == "bot_response")
            after_answer = after_answer and turn.get("role") != "bot_response"
            if turn.get("role") == "bot_response":
                last_reply_by = turn.get("askedByRef")
            if messages and turn.get("role") in ("user_query", "bot_response"):
                question_open = turn.get("role") == "user_query"

    # The run adds the current request next.
    if question_open:
        history.append(AssistantMessage(content=UNANSWERED_ANSWER))
        unanswered += 1

    # After the fold: folding an approval answer relies on its repeated id.
    dedupe_tool_call_ids(history, set())
    # Covered by the earlier rows they came from, which are the answer's parents.
    note_history_results(m.tool_call_id for m in history if isinstance(m, ToolMessage) and m.tool_call_id)
    statuses = [turn.get("status") for turn in previous_conversations if turn.get("role") == "bot_response"]
    logger.info(
        "history_seeded run_id=%s conversation_id=%s turns=%d exchanges=%d whole=%d reduced=%d omitted=%d "
        "messages=%d tokens=%d share=%d failed=%d stopped=%d source_removed=%d unanswered=%d "
        "attachment_chars=%d attachments_truncated=%d attachments_named=%d",
        context.run_id, context.conversation_id, len(previous_conversations), len(exchanges),
        len(plan.whole), plan.reduced, plan.omitted, len(history), count_tokens(history), history_tokens,
        statuses.count(FAILED), statuses.count(STOPPED), statuses.count(SOURCE_REMOVED), unanswered,
        attachments.chars_rendered(plan.whole), attachments.truncated(plan.whole),
        attachments.named,
    )
    return history


def _inject_images_into_message(
    msg: UserMessage,
    image_blocks: list[dict[str, Any]],
) -> None:
    """Convert ``image_url`` dicts to ``ImagePart`` and set multipart content."""
    from app.agent_loop_lib.core.messages import TextPart
    from app.agents.agent_loop.hooks.attachment_resolver import (
        _langchain_image_to_part,
    )

    parts = [_langchain_image_to_part(b) for b in image_blocks]
    image_parts = [p for p in parts if p is not None]
    if not image_parts:
        return

    content = msg.content
    if isinstance(content, str):
        msg.content = [TextPart(text=content), *image_parts]
    elif isinstance(content, list):
        msg.content = [*content, *image_parts]


# Two previous `_EXPLORATION_RESULT_NOTE` headers (see `domain_agents.py`)
# shipped inside tool results and tripped Azure OpenAI's jailbreak /
# content-filter shield:
#
# V1: "[SYSTEM NOTE — how to use the findings above in your answer]"
#     Blatant system-role impersonation — 400'd immediately.
# V2: "Guidance for using the findings above in the final answer:"
#     Dropped the fake role marker but kept "Rules:" + imperative bullets
#     ("Do NOT ...", "**Match...**") — still triggered the filter in
#     `planExecute` mode, where the tool result sits in the top-level LLM
#     context alongside injected phase-instruction user messages (a denser
#     instruction surface than deep mode's child-agent context).
#
# Conversations persisted under EITHER header replay their bounded
# tool-result transcripts verbatim through `_convert_conversation_turn`
# on every later turn, so both must be neutralized here or an affected
# conversation stays permanently broken. The V3 header ("About these
# findings:") is purely descriptive — see `domain_agents.py`'s comment.
_V1_NOTE_HEADER = "[SYSTEM NOTE — how to use the findings above in your answer]"
_V2_NOTE_HEADER = "Guidance for using the findings above in the final answer:"
_NEUTRAL_NOTE_HEADER = "About these findings:"

_EMPTY_ANSWER_FALLBACK = "I wasn't able to generate a response. Please try rephrasing."


def _is_empty_fallback_assistant(msg: Message) -> bool:
    return (
        isinstance(msg, AssistantMessage)
        and not msg.tool_calls
        and (msg.text or "").strip() == _EMPTY_ANSWER_FALLBACK
    )


def request_card_answers(context: Any, *, tapped: bool) -> tuple[CardAnswer, ...]:  # noqa: ANN401 - AgentContext
    """The option ids this request's card reply carried, checked against the cards the history showed; empty when
    the request is not a tapped reply, carries none, or any id does not check (the reply is then read from its text)."""
    sent = tuple(getattr(context, "card_answers", ()) or ())
    if not tapped or not sent:
        return ()
    checked = checked_card_answers(getattr(context, "previous_conversations", None), sent)
    if not checked:
        log_event(logger, "ask_card.answer_ids_unchecked", answers=len(sent))
    return checked


def _find_ask_user_question_call(
    messages: list[Message],
    start: int,
    end: int,
    answered: set[str] | None = None,
    uuids: set[str] | None = None,
) -> tuple[int | None, str | None]:
    """The last ask_user_question call in `messages[start:end]`; given `answered` (question texts)
    or `uuids` (question ids, which win), the last one that asked any of those questions."""
    results = {m.tool_call_id: m.text for m in messages if isinstance(m, ToolMessage)}
    keep_through: int | None = None
    tool_call_id: str | None = None
    for i in range(start, end):
        msg = messages[i]
        if not isinstance(msg, AssistantMessage) or not msg.tool_calls:
            continue
        for call in reversed(msg.tool_calls):
            if "ask_user_question" not in (call.name or ""):
                continue
            if uuids:
                if not uuids & asked_uuids(results.get(call.id)):
                    continue
            elif answered and not answered & _asked_questions(call.arguments, results.get(call.id)):
                continue
            keep_through = i
            tool_call_id = call.id
            break
    return keep_through, tool_call_id


def _opens_a_new_question(turn: dict[str, Any]) -> bool:
    """A user turn that asks something, as opposed to one that answers the card before it."""
    return turn.get("role") == "user_query" and not is_ask_user_question_resume_query(str(turn.get("content") or ""))


def _drop_closing_text(history: list[Message]) -> None:
    """A turn that stopped on an approval card closes with "Waiting for your approval…"; the
    answer carried that turn on from the call, so those words go (and, with them, two assistant
    messages in a row, which no transport merges)."""
    while history and isinstance(history[-1], AssistantMessage) and not history[-1].tool_calls:
        history.pop()


_SHARED_CALL_IDS = ("ask_user_question", "ask_user_question_resume")


def _append_turn(history: list[Message], messages: list[Message], tool_results_at: dict[str, int], *, fold: bool = False) -> None:
    """`fold`: this is the reply that answered an approval card. It has the stopped call again,
    settled, under the same id: its result replaces the waiting one in place and the repeat goes.
    One call, one result, and no id twice (providers refuse a repeated tool-call id). Nothing else
    is folded: some providers number their call ids per response, so a repeated id elsewhere can be
    a different call."""
    def _foldable(call_id: str | None) -> bool:
        if not fold or not call_id or call_id not in tool_results_at or call_id in _SHARED_CALL_IDS:
            return False
        earlier = history[tool_results_at[call_id]]
        return isinstance(earlier, ToolMessage) and isinstance(earlier.content, str) and earlier.content.startswith(WAITING_PREFIX)

    repeated = {m.tool_call_id for m in messages if isinstance(m, ToolMessage) and _foldable(m.tool_call_id)}
    for call_id in repeated:
        _fold_away_closing_words(history, tool_results_at[call_id], tool_results_at)
    for message in messages:
        kept = message
        if isinstance(message, ToolMessage) and message.tool_call_id in repeated:
            history[tool_results_at[message.tool_call_id]] = message
            continue
        if isinstance(message, AssistantMessage) and repeated and any(call.id in repeated for call in message.tool_calls or []):
            calls = [call for call in message.tool_calls if call.id not in repeated]
            if not calls and not message.text:
                continue
            kept = message.model_copy(update={"tool_calls": calls})
        if isinstance(kept, ToolMessage) and kept.tool_call_id:
            tool_results_at[kept.tool_call_id] = len(history)
        history.append(kept)


def _fold_away_closing_words(history: list[Message], result_at: int, tool_results_at: dict[str, int]) -> None:
    """The closing words of the turn whose waiting result is at `result_at`, still there when other
    people's rows followed that turn: they go, and those rows stay. The results recorded after them
    move up by as many places, so `tool_results_at` still points at each."""
    start = result_at + 1
    while start < len(history) and isinstance(history[start], ToolMessage):
        start += 1
    stop = start
    while stop < len(history) and parked_turn.closes_a_stopped_turn(history[stop]):
        stop += 1
    if stop == start:
        return
    del history[start:stop]
    for call_id, at in tool_results_at.items():
        if at >= stop:
            tool_results_at[call_id] = at - (stop - start)


_NO_PREFERENCE = "[No preference]"


def _resume_result(answers: str, *, typed: bool, files: str = "") -> dict[str, str]:
    """The paused call's result. "next" is said plainly: without it a model may reply
    "Got it, I'll create it" and stop there."""
    if typed:
        result = {"status": "replied", "reply": answers}
        if files.strip():
            result["files"] = files.strip()
        attached = " They attached files with it, in \"files\"." if "files" in result else ""
        result["next"] = (
            f"The user typed this in the chat instead of choosing an option.{attached} If it answers your "
            "question, carry on with the request now. If it asks for something else, do that instead."
        )
        return result
    next_step = (
        "Carry on with the request using these answers: do the next step now instead of saying what you'll do. "
        "Ask any further question with internaltools__ask_user_question, not in your reply."
    )
    if _NO_PREFERENCE in answers:
        next_step += (
            f" Where the answer is {_NO_PREFERENCE}, the user skipped it: use your best guess "
            "and say in one line which you chose. Not for who a write goes to: a skip does not confirm a person or "
            "an address, so do not write to them."
        )
    result = {"status": "answered", "answers": answers}
    # Files sent with a reply ride on it whichever way it was read: a typed reply its ids turned into selections too.
    if files.strip():
        result["files"] = files.strip()
        next_step += ' They attached files with it, in "files".'
    result["next"] = next_step
    return result


async def inject_ask_user_question_resume(
    agent: Agent, answers: str, *, typed: bool = False, files: str = "", question_uuids: set[str] | None = None,
) -> None:
    """Bind the user's card answers to the parked ask_user_question tool call.

    Web workers cannot keep the first HTTP request blocked (no hil_store).
    The first turn stops after the terminal tool; this injects the answer
    as a ToolMessage so the next request continues that tool_use, not a
    new user goal.

    History replay already has the first request's tool result (the
    questions payload) plus the empty-answer fallback AssistantMessage.
    Appending a second ToolMessage after that text is invalid, so the
    questions payload is replaced by the answers and the fallback tail is
    dropped. A turn replays as one AssistantMessage carrying every call it
    made, so the results of the other calls stay right after it.

    A card left unanswered before later chat is still that older call.
    Continuing from the later turn made the model repeat that chat; the
    follow-up belongs under the card, so later turns stay out of this run.
    """
    ctx = agent.context
    if ctx is None:
        return
    messages = await ctx.messages()
    turn_start = 0
    for i, msg in enumerate(messages):
        if isinstance(msg, UserMessage):
            turn_start = i
    # The card is the one whose questions these answers name, wherever it is: an older card answered
    # after a newer one must not take the newer call's place. Typed text names none: it is the last card.
    answered = set() if typed else _answered_questions(answers)
    uuids = set() if typed else set(question_uuids or ())
    keep_through, tool_call_id = (
        _find_ask_user_question_call(messages, 0, len(messages), answered, uuids) if answered or uuids else (None, None)
    )
    # A reply that names its card by id answers that card or none: never a later, unrelated one.
    if tool_call_id is None and not uuids:
        keep_through, tool_call_id = _find_ask_user_question_call(
            messages, turn_start, len(messages),
        )
    if tool_call_id is None and not uuids:
        keep_through, tool_call_id = _find_ask_user_question_call(
            messages, 0, turn_start,
        )
    if tool_call_id is None:
        trimmed = list(messages)
        while trimmed and _is_empty_fallback_assistant(trimmed[-1]):
            trimmed.pop()
        tool_call_id = "ask_user_question_resume"
        await ctx.clear()
        for msg in trimmed:
            await ctx.add(msg)
        await ctx.add(AssistantMessage(
            content=[],
            tool_calls=[ToolCall(
                id=tool_call_id,
                name="internaltools__ask_user_question",
                arguments={},
            )],
        ))
        # No model made this call, so it is tagged here as the label hooks tag one that runs: its
        # result is the person's own answers.
        note_tool_started(tool_call_id, "/tools/internaltools/ask_user_question", "internaltools__ask_user_question")
        note_tool_finished(tool_call_id)
    else:
        # Calls made alongside the question ran; their results stay with them.
        alongside = {call.id for call in messages[keep_through].tool_calls} - {tool_call_id}
        tool_block_end = keep_through + 1
        while tool_block_end < len(messages) and isinstance(messages[tool_block_end], ToolMessage):
            tool_block_end += 1
        await ctx.clear()
        for msg in messages[: keep_through + 1]:
            await ctx.add(msg)
        for msg in messages[keep_through + 1 : tool_block_end]:
            if msg.tool_call_id in alongside:
                await ctx.add(msg)
    await ctx.add(ToolMessage(
        content=json.dumps(_resume_result(answers, typed=typed, files=files), ensure_ascii=False),
        tool_call_id=tool_call_id,
    ))


def _scrub_legacy_system_note(text: str) -> str:
    text = text.replace(_V1_NOTE_HEADER, _NEUTRAL_NOTE_HEADER)
    return text.replace(_V2_NOTE_HEADER, _NEUTRAL_NOTE_HEADER)


def _convert_conversation_turn(
    turn: dict[str, Any], *, renderer: HistoryTurnRenderer | None = None,
) -> list[Message]:
    """One `previousConversations` entry -> zero or more agent-loop
    `Message`s. `user_query` is always a single `UserMessage`.

    `bot_response` used to always collapse to one plain-text
    `AssistantMessage`, silently dropping any tool calls that turn made —
    the model would see a past answer with no record of HOW it was
    produced, unlike the ReAct loop's OWN live turns (which always thread
    `AssistantMessage(tool_calls=[...])` -> `ToolMessage`s -> final
    `AssistantMessage`). If the turn dict carries a `tool_results` list in
    the SAME shape `result_accumulation.py` already appends to
    `all_tool_results` (`tool_name`/`result`/`status`/`tool_id`/`args`),
    it's reconstructed as that same tool_calls/ToolMessage sequence before
    the final answer.

    The Node.js conversation layer (`formatPreviousConversations`, see
    `enterprise_search/utils/utils.ts`) populates `tool_results` from each
    persisted message's already-bounded `parts` transcript (`toolName`/
    `resultSummary`/`resultPreview`/`status` — the same size-capped data
    `TranscriptCollector` writes, NOT a full-payload resend: this module
    deliberately stopped shipping `completion_data["tool_results"]`
    verbatim, see `_tool_names_from_state` in `respond.py`) — `result`
    here is that bounded summary/preview text, and `args` is best-effort
    (only present when the persisted `args` string happened to be JSON).
    """
    role = turn.get("role", "")
    content = str(turn.get("content", "")).strip()

    if role == "user_query":
        if not content:
            return []
        return [UserMessage(content=renderer.user_text(content, turn) if renderer else content)]

    if role != "bot_response":
        return renderer.other_turn(role, content, turn) if renderer else []
    content = replayed_answer(content, turn.get("status"))

    messages: list[Message] = []
    tool_results = turn.get("tool_results") or []
    tool_calls: list[ToolCall] = []
    tool_messages: list[ToolMessage] = []
    earlier_refs = 0
    for i, entry in enumerate(tool_results):
        if not isinstance(entry, dict):
            continue
        call_id = str(entry.get("tool_id") or f"history_{i}")
        args = entry.get("args")
        if isinstance(args, dict):
            args_json, _, found = rewrite_request_refs(json.dumps(args, default=str, ensure_ascii=False), None)
            args = json.loads(args_json)
            earlier_refs += found
        result = entry.get("result", "")
        tool_name = str(entry.get("tool_name") or "unknown_tool")
        tool_calls.append(ToolCall(
            id=call_id,
            name=tool_name,
            arguments=args if isinstance(args, dict) else {},
        ))
        result_str = result if isinstance(result, str) else json.dumps(result, default=str)
        result_str, _, found = rewrite_request_refs(result_str, None)
        summary_str, _, found_in_summary = rewrite_request_refs(entry.get("result_summary") or "", None)
        earlier_refs += found + found_in_summary

        artifact_id = entry.get("artifact_id")
        artifact_meta = None
        if isinstance(artifact_id, str) and artifact_id:
            display_summary = summary_str or (result_str[:200] if result_str else "")
            artifact_meta = ToolMessageMeta(
                artifact_id=artifact_id,
                summary=display_summary,
                tool_name=tool_name,
                tool_args=args if isinstance(args, dict) else None,
                result_schema=None,
                original_token_count=0,
                turn_index=-1,
            )
            compact_lines = [
                f"[artifact:{artifact_id}]",
                f"tool: {tool_name}",
            ]
            if isinstance(args, dict) and args:
                args_str = json.dumps(args, default=str)
                if len(args_str) > 200:
                    args_str = args_str[:200] + "..."
                compact_lines.append(f"args: {args_str}")
            if display_summary:
                compact_lines.append(f"summary: {display_summary}")
            compact_lines.append(
                f'hint: Use retrieve_artifact_content(artifact_id="{artifact_id}") '
                "to read, filter, and curate this data before using it"
            )
            result_str = "\n".join(compact_lines)

        tool_messages.append(ToolMessage(
            content=_scrub_legacy_system_note(result_str),
            tool_call_id=call_id,
            is_error=entry.get("status") == "error",
            artifact_meta=artifact_meta,
        ))

    if earlier_refs:
        # Saved before refs were stored as URLs. Left in, an old `ref1` would
        # resolve to whatever this request numbers `ref1`.
        logger.info(
            "history: made %d citation ref(s) from an earlier request uncitable in %d replayed tool result(s)",
            earlier_refs, len(tool_messages),
        )
    if tool_calls:
        messages.append(AssistantMessage(content=[], tool_calls=tool_calls))
        messages.extend(tool_messages)
    if content:
        answer = _scrub_legacy_system_note(content)
        if renderer:
            answer = renderer.answer_text(answer, turn)
        messages.append(AssistantMessage(content=answer))
    return messages


__all__ = ["PipesHubAgentFactory", "history_messages"]
