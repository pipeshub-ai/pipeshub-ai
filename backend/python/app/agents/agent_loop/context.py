"""`AgentContext`: focused per-request context for the agent-loop adapter
layer's tool execution and prompt building — the Phase 3 replacement for
threading a full `ChatState` through `PipesHubToolAdapter`/`PipesHubToolLoader`.

`ChatState` (`app.modules.agents.qna.chat_state`) still exists and is still
built by `build_initial_state()` — now the shared state constructor for
every agent-loop entry point (`stream_bridge.run_agent_loop_stream()`,
`stream_bridge.run_chat_stream()`) after LangGraph's removal.
`AgentContext` doesn't replace it — it's a narrower, validated view
constructed from the same route-handler inputs, carrying only what tool
execution and prompt assembly need.

`ToolInstanceCreator` (`app.agents.agent_loop.instance_creator`) accepts an
`AgentContext` and reads typed fields (``config_service``, ``logger``,
``tool_to_toolset_map``, ``toolset_configs``, ``user_id``) directly from it.
PipesHub tool classes read and mutate `AgentContext.tool_state` — a plain
`ChatState`-shaped dict seeded once from the identity/service fields below,
then shared by reference across every tool call for the life of the request.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator

from app.modules.agents.chat_extension import get_chat_extension
from harness_core.effects.flow import (
    FlowRule,  # noqa: TC001 - pydantic resolves the field type at runtime
)
from harness_core.security.secrets import EMPTY_SECRETS
from harness_core.tool_identity import (
    ToolBinding,  # noqa: TC001 - pydantic resolves the field type at runtime
)

if TYPE_CHECKING:
    from app.services.artifact_registry.models import Actor


def _user_key_of(user_info: Any) -> str:  # noqa: ANN401
    """The graph user key the route read with the user's details: `_key` from the agent route, `userKey`
    from the chat route. Empty when neither was read."""
    if not isinstance(user_info, dict):
        return ""
    for field in ("_key", "userKey"):
        key = user_info.get(field)
        if isinstance(key, str) and key:
            return key
    return ""


def _card_answers(raw: Any) -> tuple[Any, ...]:  # noqa: ANN401 - request JSON
    from app.agents.agent_loop.card_answers import parse_card_answers

    return parse_card_answers(raw)


def _answer_choice(raw: Any) -> Any:  # noqa: ANN401 - request JSON
    """The pick Node sent. One that is present but does not parse still makes a re-answer (read-only, nothing
    applied): a turn started by a pick never runs with every tool."""
    from app.agents.agent_loop.answer_choices import (
        ChosenAnswerChoice,
        parse_chosen_answer_choice,
    )

    if raw is None:
        return None
    return parse_chosen_answer_choice(raw) or ChosenAnswerChoice("", ())


def _tool_approval_answer(raw: Any) -> Any:  # noqa: ANN401
    """The request's answer to an approval card, or None when it has none or it's malformed."""
    if not isinstance(raw, dict):
        return None
    from pydantic import ValidationError

    from app.agents.agent_loop.tool_approvals import ToolApprovalAnswer

    try:
        return ToolApprovalAnswer.model_validate(raw)
    except ValidationError:
        return None


if TYPE_CHECKING:
    from app.harness.credentials.tool_credentials import ToolCredentials
    from harness_core.security.secrets import SecretSet


class AgentContext(BaseModel):
    """Per-request context for tool execution and prompt building."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    # Cached once per request — SourceCatalog.from_state walks agent_knowledge
    # and re-renders a few KB of routing text; prompt_builder + domain_agents
    # both need the same catalog in one turn.
    _source_catalog: Any = PrivateAttr(default=None)
    _credentials: ToolCredentials | None = PrivateAttr(default=None)
    # Whether others read this run's answer (`ChatExtension.read_by_others`), asked once per run.
    _read_by_others: bool | None = PrivateAttr(default=None)
    # The sources this turn's model calls may name; the prompts and the answer's label read this one value.
    _named_sources: Any = PrivateAttr(default=None)
    # The chat's files this turn's model calls are told about (`told_files.ToldFiles`).
    _told_files: Any = PrivateAttr(default=None)
    # One ledger per request so `retrieval_context` frames carry only what
    # is new since the last tool call, not the whole accumulated set.
    _retrieval_ledger: Any = PrivateAttr(default=None)
    # Every model call of the request, for the opt-in `run_usage` frame.
    _usage_ledger: Any = PrivateAttr(default=None)
    _run_usage_claimed: bool = PrivateAttr(default=False)
    # The request's own Authorization header (`node_authorization`): private, so no dump or log of the context has it.
    _node_authorization: str | None = PrivateAttr(default=None)

    # Who is driving this run. `assistant` is the default chat assistant (and Universal
    # Agent Mode). Defaults to the most restricted value.
    invocation: Literal["assistant", "saved_agent", "sub_agent"] = "saved_agent"

    # Identity
    org_id: str
    user_id: str
    user_email: str
    # The asker's graph user key, which a skill's `createdBy` holds. `user_id` is the account id the
    # request was signed with: another kind of id, so the two are never compared with each other.
    user_key: str = ""
    # Who owns the artifacts the run makes; see `chat_state.ChatState`.
    artifact_owner_user_id: str = ""
    # Whose grants knowledge reads are checked under; see `chat_state.ChatState`. Empty: user_id.
    knowledge_user_id: str = ""
    # A service-account agent: its actions use the agent's own connections (`credential_owner`).
    service_agent: bool = False
    # Whose provider prompt cache this run may share; see `prompt_cache.principal`.
    cache_principal_id: str = ""
    user_info: dict[str, Any] = Field(default_factory=dict)
    org_info: dict[str, Any] = Field(default_factory=dict)
    is_service_account: bool = False
    # Whose connections the request's tools use: the user, or a service-account agent (SS2).
    credential_owner: str | None = None
    # The Agent Builder agent this turn runs as; None for plain chat and Universal Agent Mode (FG2 and main's
    # per-tool approvals: its approval rules).
    agent_key: str | None = None
    # What the conversation's history read, as Node labelled it (FG2); None: nobody can vouch for it.
    history_label: dict[str, Any] | None = None
    # The flow rules Node resolved for this turn (its verified X-PipesHub-Resolved); None: the request carried none.
    resolved_flow_rules: tuple[FlowRule, ...] | None = None
    send_user_info: bool = True
    # Org-wide answer language set in Labs; None leaves each agent to its own prompt.
    response_language: str | None = None

    # Services (injected, not serializable)
    retrieval_service: Any = None
    graph_provider: Any = None
    config_service: Any = None
    blob_store: Any = None
    logger: Any = None
    llm: Any = None

    # Tool config
    agent_toolsets: list[dict[str, Any]] = Field(default_factory=list)
    tool_to_toolset_map: dict[str, str] = Field(default_factory=dict)
    toolset_configs: dict[str, dict[str, Any]] = Field(default_factory=dict)
    # Harness runs only: what an extension point (the write identity port, OWD-18) keeps for the run, by its own key.
    # Empty in this build and in today's loop.
    extension_state: dict[str, Any] = Field(default_factory=dict)
    web_search_config: dict[str, Any] | None = None
    # Deep research: the research method in the prompt, more turns and a larger web budget.
    deep_research: bool = False
    # Whose web allowance the web tools draw on: one chat answer's, or a long-running run's (a coding engine run,
    # whose USD budget is the real limit: ``app.web.budget``). Set before the tools load.
    web_scope: Literal["answer", "run"] = "answer"
    # No provider is set up org-wide: the prompt says so, so the model answers instead of hunting for a web tool.
    web_search_unset: bool = False

    # MCP servers — parallel to the toolset fields above. `mcp_servers` is the
    # attached/authenticated instance metadata (from `agent.py`'s chat handler);
    # `mcp_server_configs` is SENSITIVE (contains resolved credentials, keyed by
    # instanceId). Consumed by `MCPAccessResolver`/`MCPToolProvider`
    # (`app/agents/agent_loop/mcp_access.py` / `mcp_tool_loader.py`).
    mcp_servers: list[dict[str, Any]] = Field(default_factory=list)
    mcp_server_configs: dict[str, dict[str, Any]] = Field(default_factory=dict)
    # API toolset operations the agent may call, as stored on the agent:
    # `"<instanceId>:<toolName>"` (see `app/agents/openapi/attachments.py`).
    api_toolset_tools: list[str] = Field(default_factory=list)

    # Knowledge config
    has_knowledge: bool = False
    apps: list[str] | None = None
    kb: list[str] | None = None
    agent_knowledge: list[dict[str, Any]] | None = None
    # Names of skills explicitly assigned to this agent in Agent Builder
    # (`AGENT_HAS_SKILL` edges — see `_parse_skills`/`_create_skill_edges`
    # in `api/routes/agent.py`). Empty/None means no explicit assignment:
    # `skills_wiring.build_skill_manager` then leaves the manager
    # unwrapped: the running user's own skills and the builtins. Non-empty
    # triggers a `ScopedSkillManager` wrap that narrows the catalog/search/
    # activation surface to exactly this allowlist.
    agent_skills: list[str] | None = None
    # Set where ``agent_skills`` is a run's whole offer (a durable run): the names among them the agent itself
    # assigns, which its owner grants. The rest are judged by the asker's own access. None: all are assigned.
    agent_assigned_skills: list[str] | None = None
    # Graph user key of the agent's owner. An assigned skill is loaded only while this
    # person can still see it (`manager_factory._agent_grant_owners`).
    agent_owner_key: str | None = None
    connector_configs: dict[str, Any] | None = None
    filters: dict[str, Any] | None = None
    has_sql_connector: bool = False
    has_sql_knowledge: bool = False
    has_slack_connector: bool = False
    has_slack_knowledge: bool = False
    has_code_connector: bool = False
    has_code_knowledge: bool = False
    is_multimodal_llm: bool = False
    # The user's question for this turn. Reaches tools that need to know what
    # is being asked -- `fetch_record` ranks an over-budget record's blocks
    # against it (see `record_block_selection`). Empty when a caller builds a
    # context without one; every consumer treats that as "no opinion".
    query: str = ""

    # TEMPORARY token-savings experiment — see `RecordIdShortener` in
    # `utils/chat_helpers.py`. Opt-in per request (`ChatQuery.
    # enableRecordIdShortening`, default False). Read by every knowledge
    # tool's lazy-creation site via `tool_state["enable_record_id_shortening"]`
    # (mirrored here for typed access) before minting a shortener — never
    # created when this is False, so full record ids pass through unchanged.
    enable_record_id_shortening: bool = False

    # Opt-in per request (`ChatQuery.includeRetrievalContext`). When True the
    # stream carries CUSTOM `retrieval_context` frames naming the records and
    # blocks that reached the model, and a `run_usage` frame. Off by default:
    # it is measurement surface, not product behaviour.
    include_retrieval_context: bool = False

    # Image attachment blocks (LangChain ``image_url`` dicts) resolved by
    # ``resolve_attachments_for_goal`` for the current turn. Consumed by
    # ``shape_image_injection`` (PRE_MODEL hook) to inject ``ImagePart``
    # objects into the initial ``UserMessage`` on every model call.
    attachment_image_blocks: list[dict[str, Any]] = Field(default_factory=list)

    # Agent config
    system_prompt: str | None = None
    instructions: str | None = None
    # Org-level custom instructions from the workspace "Custom Instructions"
    # settings page (Node.js `customSystemPrompt*` fields). Injected for
    # Chat Assistant `/chat/stream` modes AND Universal Agent Mode
    # (`agentIdPlaceholder` via `agent.py`). Real Agent Builder agents never
    # populate this field — they use their own `system_prompt`/`instructions`.
    custom_instructions: str | None = None
    # Author-set instructions from a Project this conversation is linked to
    # (Node `ProjectService.buildContext` -> `applyProjectContext` ->
    # `ChatQuery.projectInstructions`). Rendered as its own prompt section
    # (see `prompt_builder.py`), distinct from `instructions` (agent-specific)
    # and `custom_instructions` (org-level) — never touches agent identity.
    project_instructions: str | None = None
    # The project those instructions came from (`ChatQuery.projectId`): the
    # answer's label names it, so only people who can open it read the answer.
    project_id: str | None = None
    # A project chat: every tool loaded is one enabled on the project (Node
    # narrows `tools` to them), which `tool_approvals.decide` relies on.
    project_tools_selected: bool = False
    timezone: str | None = None
    current_time: str | None = None
    # The UTC day a durable run was admitted, the same for every attempt of it; None outside one.
    admitted_on: str | None = None
    # G-52: the person's locale (BCP 47), which sets the answer's language unless they write in another.
    locale: str | None = None

    # Mutable per-request state
    conversation_id: str | None = None
    # Server-owned durable run identity. Public request bodies cannot set it.
    durable_run_id: str | None = None
    durable_checkpoint_store: Any = None
    # A run the agent harness assembled (``ToolEnvironment``): its MCP servers go through the MCP hub when MCP_HUB is
    # unset (D-MCP-1); a classic chat's do only when an operator sets it.
    harness_run: bool = False
    # Whose call a connector toolset makes against the vendor budget it shares with sync (G-31,
    # ``app.services.rate_budget``): a classic chat is a person waiting; the harness sets it from the run kind.
    rate_priority: str = "interactive"
    has_ui_client: bool = False
    # Per-tool approvals (`tool_approvals.py`): the client (only the web app can answer a card), the
    # agent, and the person's answer to an approval card, when this request carries one.
    client_name: str | None = None
    is_assistant: bool = False
    chat_streaming: bool = True
    # False: the caller's token may not write skills (no `skill:write`), so the run may not either.
    can_write_skills: bool = True
    tool_approval: Any = None
    # A card reply's option ids (`card_answers.CardAnswer`), as sent; the build keeps them only once they check
    # against a card the history showed.
    card_answers: tuple[Any, ...] = ()
    # Whether text typed after a card answers it, as the server decided when it stored the message; None: not decided
    # (the card's expiry is read against the clock).
    open_card_reply: bool | None = None
    # The pick that started this turn (`answer_choices.ChosenAnswerChoice`): the turn answers the question again
    # with that choice applied, and only read-only tools may run.
    answer_choice: Any = None
    # A turn a schedule fired (ADR-SCH-02 D4): its firing, and until when an ask may wait for the person (epoch s).
    schedule_firing_id: str | None = None
    ask_deadline: float | None = None

    # Conversation history (for multi-turn seeding)
    previous_conversations: list[dict[str, Any]] = Field(default_factory=list)
    # Per-request values an edition's chat hooks read (see `chat_extension`);
    # empty unless the edition sets some.
    extensions: dict[str, Any] = Field(default_factory=dict)

    # Populated by `PipesHubToolLoader.load()`: toolset registry name ->
    # `"not_authenticated"` (configured, `ToolsetAuthError`/auth-flavored
    # `ValueError` from `ToolInstanceCreator`) | `"misconfigured"`
    # (`ClientConfigError`, e.g. `ToolsetMisconfiguredError`: settings a retry
    # cannot fix, its message in `toolset_misconfigurations`) | `"error"` (any other load
    # failure). Read by `PipesHubGlobalCatalogFallback` (auth-aware
    # `search_tools` reasons) and `capability_summary.py` (proactive
    # "needs authentication" flagging) — see `tool_loader.py`'s per-toolset
    # try/except for how this gets populated. Also mirrored onto
    # `tool_state["toolset_load_failures"]` (same dict object — see
    # `_seed_tool_state`) so `build_capability_summary(state)` can read it
    # without a hard dependency on `AgentContext`.
    toolset_load_failures: dict[str, str] = Field(default_factory=dict)
    # Toolset registry name -> the admin-facing fix, for each `"misconfigured"`
    # entry above. Mirrored onto `tool_state` the same way.
    toolset_misconfigurations: dict[str, str] = Field(default_factory=dict)
    # Toolset registry name -> `ClientConfigError.fix` (code-written words for the person) for each
    # `"misconfigured"` entry that has one: what a run that cannot start without the toolset tells them.
    toolset_config_fixes: dict[str, str] = Field(default_factory=dict)

    # Populated by `MCPToolProvider.load_into()` (`mcp_tool_loader.py`): one
    # entry per attached MCP instance whose runtime discovery/registration
    # failed (timeout, connection error, ...) — soft-skip, not a hard-block
    # (unlike the chat-route's attach-time authentication hard-block). Mirrored
    # onto `tool_state["mcp_tool_load_failures"]` the same way
    # `toolset_load_failures` is, for the same reason (see comment above).
    mcp_tool_load_failures: list[dict[str, Any]] = Field(default_factory=list)

    # MCP servers whose sign-in lacked a scope this request, for the reply's sign-in card
    # (`mcp_sign_in.py`).
    mcp_sign_in_needed: list[dict[str, Any]] = Field(default_factory=list)
    # The agent's MCP servers this reply goes without, as the `notice` parts that say so (`mcp_tool_loader.py`).
    mcp_unused_notices: list[dict[str, Any]] = Field(default_factory=list)
    # A durable run started in the web app: Node draws the card, so the run has no client name of its own.
    durable_web_app: bool = False

    # `{"instanceId", "name", "instructions"}` for each loaded MCP server whose `initialize`
    # result carried instructions, for the capability summary. Empty in a run others read (`read_by_others`).
    mcp_server_instructions: list[dict[str, Any]] = Field(default_factory=list)

    # Group names (as registered on the per-request `ToolRegistry`, i.e.
    # `PipesHubToolLoader`'s `group_name`, not the registry's raw toolset
    # key) that loaded with `essential=True` metadata (see `@Toolset`/
    # `ToolsetBuilder.as_essential()`) THIS request — e.g. "retrieval"/
    # "knowledgehub" only when knowledge is attached. `factory.py` derives
    # `AgentSpec.pinned_toolsets` from this list instead of a hardcoded
    # pin list, so these toolsets stay visible from turn 0 under lazy tool
    # disclosure regardless of whatever else got grouped this request.
    essential_toolset_names: list[str] = Field(default_factory=list)

    # Populated by `PipesHubToolLoader.load()`: each connector tool's registered
    # name -> the configured toolset (type, instance) it was built for, and its
    # own tool name. The durable catalog maps tools to their pinned ids from
    # this, never from a name or path (P2.2).
    tool_bindings: dict[str, ToolBinding] = Field(default_factory=dict)

    # `EventSink` (`app.modules.agents.event_sink`) for hooks that must push
    # SSE events mid-run (e.g. Phase 5's `ask_user_question_sse` hook) — the
    # `SSEEventEmitter` implementation is wired in by Phase 7; `None` here
    # just means "no streaming client for this call" (e.g. background/test
    # runs), matching how `has_ui_client=False` is handled today.
    event_sink: Any = None

    # `TranscriptCollector` (`protocol/transcript_collector.py`) for this
    # request — `None` for `protocol == "legacy"` (parts-transcript is an
    # `agui`-only feature) or whenever there's no streaming client. Set by
    # `PipesHubAgentFactory._build_event_emitter` at the same point
    # `event_sink`/`protocol` are known; read by `AnswerFinalizer`
    # (`respond.py`) once the run completes to fill `completion_data["parts"]`.
    transcript_collector: Any = None

    # Negotiated wire protocol for this request — "legacy" (default) or
    # "agui". Set once by `stream_bridge.py` from the route's resolved
    # protocol (see `app/api/routes/agent.py::chat_stream`). Drives both
    # which `EventEmitter` `PipesHubAgentFactory` wires onto the runtime
    # AND which `ProtocolFormatter` the direct `EventSink` writers use
    # (see `formatter` property below) — one flag, no parallel code paths
    # inside any individual producer.
    protocol: str = "legacy"

    # The top-level agent's `run_ctx.run_id` — set here BEFORE `factory.
    # create()` runs (from the client-supplied/generated `runId`, by
    # `stream_bridge.py`) so `factory.create()` can pass it
    # into `Agent(..., run_id=...)` and get the SAME value back on
    # `agent.run_ctx.run_id`; re-assigned (a no-op when already set, or
    # filled in for callers that never set it) right after `Agent()`
    # construction for exactly that reason. `AnswerFinalizer`/
    # `clarification`/hooks never hold an `Agent`/`RunContext` reference
    # themselves, but `AGUIFormatter` needs a `runId` to stamp onto the
    # frames it builds directly (STATE_SNAPSHOT, RUN_FINISHED, RUN_ERROR,
    # CUSTOM). `None` until then; irrelevant for `LegacyFormatter`.
    run_id: str | None = None

    # The chat's `aclVersion` from the Node AI payload (None for callers that
    # send none). Keys the chat-content access cache; preview/download paths
    # never have one and are never served from a cache.
    acl_version: int | None = None

    # Stop Generation (Phase 3a): the `CancellationToken` this request's
    # `RunCancellationRegistry` entry was registered with — `None` for
    # every caller that didn't supply a `runId` (background/test runs,
    # callers predating this field). Read by `factory.create()` to wire
    # `AgentRuntime.cancellation_token`, which `Agent.__init__` already
    # turns into a PRE_TURN `check_not_cancelled` guard and a per-tool-call
    # check (`install_turn_guards`, `agent_loop_lib/agent/__init__.py`) —
    # this field is the ONLY plumbing Phase 3a needed to add on this side.
    cancellation_token: Any = None

    # Per-request agent_loop_lib `SandboxManager` (only set when code
    # execution is enabled for this request — see
    # `PipesHubAgentFactory._register_coding_sandbox`). Stashed here rather
    # than threaded through `create()`'s return value so
    # `stream_bridge.py`'s `_produce()` can tear every provisioned sandbox
    # down in its `finally` block without widening the `(Agent, AgentRuntime)`
    # contract `test_factory_wiring.py` asserts throughout.
    sandbox_manager: Any = None

    # Durable harness filesystem for resumed/dispatched runs. These injected
    # services are excluded from serialization so neither blob bytes nor
    # storage credentials can accidentally enter a checkpoint.
    virtual_filesystem: Any = Field(default=None, exclude=True)
    workspace_manifest: Any = Field(default=None, exclude=True)

    # Files of every skill `load_skill` loaded in this run (`skills/<name>/<path>` -> bytes). Each tool call runs in
    # its own task, so a skill loaded in one call reaches a later `run_code` only through this run-wide map, which
    # `sandbox_bridge.coding_sandbox_skill_staging` stages into each code run.
    skill_sandbox_files: dict[str, bytes] = Field(default_factory=dict, exclude=True)

    # Flipped to True by `sandbox_bridge.py::coding_sandbox_artifact_bridge`
    # the moment ANY `run_code` call (top-level or from a spawned
    # `coding_agent` child — both dispatch through this same shared
    # `AgentContext`) produces at least one artifact.
    artifacts_produced_this_run: bool = False
    # Every `ArtifactMetadata.model_dump()` registered via
    # `ArtifactRegistryService` during this run (any agent in the spawn
    # tree — same shared `AgentContext`), appended by
    # `sandbox_bridge.py`/the artifact agent tools. Read by
    # `spawn_scheduler`/`AgentResult` propagation so a parent/sibling agent
    # can see and reuse artifacts a child produced without re-querying the
    # registry. Append-only for the life of the request; never cleared.
    artifacts_registered_this_run: list[dict[str, Any]] = Field(default_factory=list)
    # `"{artifact_id}:{version}"` keys already DELIVERED to the user this
    # request (SSE `artifact` event emitted + `::artifact` marker queued).
    # A model that re-runs the same code re-registers the same content —
    # content-hash dedup keeps the version identical, and this set keeps
    # the delivery pipeline from attaching the same download card N times
    # (see `sandbox_bridge._register_run_code_artifacts`).
    delivered_artifact_versions: set[str] = Field(default_factory=set)
    # Bounds `completion_gate`'s empty-response nudges so a genuinely
    # stuck run terminates rather than looping until `max_turns`.
    completion_gate_nudges: int = 0

    # The top-level `AgentSpec` for this request (same object `factory.py`
    # builds `Agent` from), stashed here so `hooks/citations.py` can grant
    # `dynamic_fetch_full_record` to it too — not just to whichever
    # `RunScope` happened to call retrieval. Under domain-agent composition
    # that's always the `internal_exploration_agent` CHILD, never the
    # top-level agent itself, so without this reference the agent that
    # delegated the search could never fetch a full record it decides it
    # needs after reading the delegate's summary. `Any` (not `AgentSpec`)
    # to avoid a hard dependency from this adapter-layer module onto
    # `agent_loop_lib.agent.spec`.
    root_agent_spec: Any = None

    # Set once in factory.create() from the intent call (or the regex fallback
    # when skip_intent is active). Read by retrieval/search to frame the
    # candidate-list header (imperative vs optional). The list itself is
    # appended whenever any incomplete record exists, regardless of this flag.
    # Tree-wide: top-level agent and every spawned child share this context.
    needs_whole_document: bool = False

    # The model identifier passed to factory.create() — used by the
    # fetch-tool block cap. Stored here (not only on the transport) so
    # ensure_fetch_full_record_available() (called from attachment_resolver,
    # outside _build_hooks) can reach it without the TransportRegistry.
    model_name: str = ""

    # Model profile fields threaded from etcd llm_config at the route layer.
    # Passed to `from_chat_state` rather than assigned afterwards:
    # `model_post_init` resolves this request's image policy from
    # `llm_provider`, so a provider set after construction would leave the
    # admission on the unknown-provider default while the wire cap
    # (`factory.create`) used the real one.
    # `""` / None are safe defaults for tests and CLI runs that don't
    # go through get_llm_for_chat.
    llm_provider: str = ""
    context_length: int | None = None
    # The model's contextLength exactly as configured: None when unset, where
    # `context_length` may hold a route's default. Sizes the agent's context
    # budget, which otherwise comes from a table keyed by model name.
    configured_context_window: int | None = None
    is_reasoning_model: bool = False

    # Record IDs for which dynamic_fetch_full_record was called this request.
    # Written directly by _FetchFullRecordTool.execute() (citations.py /
    # ops/fetch.py) as each fetch completes. Read by retrieval.py/search.py
    # to exclude already-fetched records from their own candidate-list
    # rendering. Pydantic BaseModel requires default_factory for mutable
    # defaults.
    full_records_fetched: set[str] = Field(default_factory=set)

    # The live, mutable ChatState-shaped dict PipesHub tools read/write
    # through unchanged — see module docstring. Populated by
    # `model_post_init`.
    tool_state: dict[str, Any] = Field(default_factory=dict)

    @field_validator("configured_context_window", mode="before")
    @classmethod
    def _window_or_none(cls, value: Any) -> int | None:  # noqa: ANN401
        # Model config is admin-entered JSON. Only a whole number, or one written
        # as digits, is a window: `true` or 1.5 means "not configured", never 1.
        if isinstance(value, bool):
            return None
        if isinstance(value, float):
            value = int(value) if value.is_integer() else None
        elif isinstance(value, str):
            text = value.strip()
            value = int(text) if text.isascii() and text.isdigit() else None
        return value if isinstance(value, int) and value > 0 else None

    @property
    def model_profile(self) -> Any:
        """Resolved `ModelProfile` for this request.

        Lazily imports ``model_tier`` to avoid import-time overhead on
        routes that don't use tier-aware prompts.  Returns ``UNKNOWN_PROFILE``
        when model info isn't available (tests, CLI).
        """
        from app.agents.agent_loop.model_tier import UNKNOWN_PROFILE, ModelProfile

        if not self.llm_provider and not self.model_name:
            return UNKNOWN_PROFILE
        return ModelProfile.resolve(
            provider=self.llm_provider or "",
            model_name=self.model_name,
            context_length=self.context_length,
            is_reasoning=self.is_reasoning_model,
        )

    @property
    def formatter(self) -> Any:
        """`ProtocolFormatter` for this request's negotiated `protocol` —
        see `protocol/formatter.py`. Both formatters are stateless, so this
        returns the shared module-level singleton rather than allocating a
        new instance on every access (this property is read multiple times
        per streamed chunk). Imported lazily to avoid a hard import-time
        dependency from this narrow adapter-context module onto the
        protocol package."""
        from app.agents.agent_loop.protocol.formatter import (
            AGUI_FORMATTER,
            LEGACY_FORMATTER,
        )

        return AGUI_FORMATTER if self.protocol == "agui" else LEGACY_FORMATTER

    @property
    def artifact_actor(self) -> Actor:
        """The `Actor` artifacts are created and read as; see `artifact_owner`."""
        from app.services.artifact_registry.models import artifact_owner

        return artifact_owner({
            "org_id": self.org_id,
            "user_id": self.user_id,
            "artifact_owner_user_id": self.artifact_owner_user_id,
            "run_id": self.run_id,
            "acl_version": self.acl_version,
            "conversation_id": self.conversation_id,
            "is_service_account": self.is_service_account,
        })

    @property
    def artifact_registry(self) -> Any:
        """`ArtifactRegistryService` for this request — `None` when either
        `graph_provider` or `blob_store` isn't wired (background/test runs
        with no DB/storage access). Constructed on each access rather than
        cached: no I/O happens in its `__init__`, and this way it always
        reflects the current `graph_provider`/`blob_store` if either is
        ever swapped mid-request. Imported lazily to avoid a hard
        import-time dependency from this narrow adapter-context module onto
        the artifact registry package."""
        if self.graph_provider is None or self.blob_store is None:
            return None
        from app.services.artifact_registry import ArtifactRegistryService

        return ArtifactRegistryService(self.graph_provider, self.blob_store)

    @classmethod
    def from_chat_state(
        cls, state: dict[str, Any], *, event_sink: Any = None, protocol: str = "legacy",
        llm_provider: str = "", context_length: int | None = None,
        configured_context_window: int | None = None,
        is_reasoning_model: bool = False, run_id: str | None = None,
        cancellation_token: Any = None,
        invocation: Literal["assistant", "saved_agent", "sub_agent"] = "saved_agent",
    ) -> "AgentContext":
        """Builds an `AgentContext` from an already-built `ChatState` dict
        (Phase 8, `stream_bridge.py`) rather than re-deriving every field a
        second time. `build_initial_state()` (`chat_state.py`) already does
        100% of the derivation work every agent-loop entry point needs —
        apps/kb extraction from `knowledge`, `tool_to_toolset_map`,
        `has_sql_knowledge`, etc. — so this simply lifts the identity/
        service/config fields out for typed access while passing the
        SAME dict through as `tool_state`. That
        dict-identity is deliberate: `model_post_init`'s `setdefault()` calls
        below are then no-ops (every key already exists with its real,
        already-derived value), and every PipesHub tool mutates the one dict
        both this context and `RespondPipeline` read from.
        """
        authorization = state.pop("node_authorization", None)
        firing = state.get("schedule_firing")
        firing_id = firing.get("firingId") if isinstance(firing, dict) else None
        deadline = firing.get("askDeadline") if isinstance(firing, dict) else None
        ask_deadline = float(deadline) if isinstance(deadline, (int, float)) and not isinstance(deadline, bool) else None
        context = cls(
            org_id=state.get("org_id", ""),
            user_id=state.get("user_id", ""),
            artifact_owner_user_id=state.get("artifact_owner_user_id") or state.get("user_id", ""),
            knowledge_user_id=state.get("knowledge_user_id") or state.get("user_id", ""),
            service_agent=bool(state.get("service_agent", False)),
            cache_principal_id=state.get("cache_principal_id") or f"user:{state.get('user_id', '')}",
            user_email=state.get("user_email", ""),
            user_key=_user_key_of(state.get("user_info")),
            user_info=state.get("user_info") or {},
            org_info=state.get("org_info") or {},
            is_service_account=bool(state.get("is_service_account", False)),
            credential_owner=state.get("credential_owner"),
            agent_key=state.get("agent_key"),
            history_label=state.get("history_label"),
            resolved_flow_rules=state.get("resolved_flow_rules"),
            send_user_info=state.get("send_user_info", True) is not False,
            response_language=state.get("response_language"),
            retrieval_service=state.get("retrieval_service"),
            graph_provider=state.get("graph_provider"),
            config_service=state.get("config_service"),
            blob_store=state.get("blob_store"),
            logger=state.get("logger"),
            llm=state.get("llm"),
            agent_toolsets=state.get("agent_toolsets") or [],
            tool_to_toolset_map=state.get("tool_to_toolset_map") or {},
            toolset_configs=state.get("toolset_configs") or {},
            mcp_servers=state.get("mcp_servers") or [],
            mcp_server_configs=state.get("mcp_server_configs") or {},
            api_toolset_tools=state.get("api_toolset_tools") or [],
            web_search_config=state.get("web_search_config"),
            deep_research=bool(state.get("deep_research", False)) and bool(state.get("web_search_config")),
            web_search_unset=bool(state.get("web_search_unset", False)) and not state.get("web_search_config"),
            has_knowledge=bool(state.get("has_knowledge", False)),
            apps=state.get("apps"),
            kb=state.get("kb"),
            agent_knowledge=state.get("agent_knowledge"),
            agent_skills=state.get("agent_skills"),
            agent_owner_key=state.get("agent_owner_key"),
            connector_configs=state.get("connector_configs"),
            filters=state.get("filters"),
            has_sql_connector=bool(state.get("has_sql_connector", False)),
            has_sql_knowledge=bool(state.get("has_sql_knowledge", False)),
            has_slack_connector=bool(state.get("has_slack_connector", False)),
            has_slack_knowledge=bool(state.get("has_slack_knowledge", False)),
            has_code_connector=bool(state.get("has_code_connector", False)),
            has_code_knowledge=bool(state.get("has_code_knowledge", False)),
            is_multimodal_llm=bool(state.get("is_multimodal_llm", False)),
            query=str(state.get("query") or ""),
            enable_record_id_shortening=bool(state.get("enable_record_id_shortening", False)),
            include_retrieval_context=bool(state.get("include_retrieval_context", False)),
            system_prompt=state.get("system_prompt"),
            instructions=state.get("instructions"),
            custom_instructions=state.get("custom_instructions"),
            project_instructions=state.get("project_instructions"),
            project_id=state.get("project_id"),
            project_tools_selected=bool(state.get("project_tools_selected", False)),
            timezone=state.get("timezone"),
            current_time=state.get("current_time"),
            admitted_on=state.get("admitted_on"),
            locale=state.get("locale"),
            conversation_id=state.get("conversation_id"),
            durable_run_id=state.get("harness_run_id"),
            durable_checkpoint_store=state.get("harness_checkpoint_store"),
            has_ui_client=bool(state.get("has_ui_client", False)),
            client_name=(
                state["client_name"]
                if isinstance(state.get("client_name"), str)
                else None
            ),
            is_assistant=bool(state.get("is_assistant_chat", False)),
            chat_streaming=state.get("chat_streaming", True) is not False,
            can_write_skills=state.get("can_write_skills", True) is not False,
            tool_approval=_tool_approval_answer(state.get("tool_approval")),
            card_answers=_card_answers(state.get("card_answers")),
            open_card_reply=state.get("open_card_reply") if isinstance(state.get("open_card_reply"), bool) else None,
            answer_choice=_answer_choice(state.get("answer_choice")),
            schedule_firing_id=firing_id if isinstance(firing_id, str) else None,
            ask_deadline=ask_deadline,
            previous_conversations=state.get("previous_conversations") or [],
            virtual_filesystem=state.get("virtual_filesystem"),
            workspace_manifest=state.get("workspace_manifest"),
            extensions=get_chat_extension().context_extensions(state),
            event_sink=event_sink,
            protocol=protocol,
            llm_provider=llm_provider,
            context_length=context_length,
            configured_context_window=configured_context_window,
            is_reasoning_model=is_reasoning_model,
            run_id=run_id,
            acl_version=state.get("acl_version"),
            cancellation_token=cancellation_token,
            invocation=invocation,
            tool_state=state,
        )
        context._node_authorization = authorization if isinstance(authorization, str) and authorization else None
        return context

    def node_authorization(self) -> str | None:
        """The request's own Authorization header, for a call to Node as this person; None when it had none."""
        return self._node_authorization

    def model_post_init(self, __context: Any) -> None:  # noqa: ANN401
        for key, value in self._seed_tool_state().items():
            self.tool_state.setdefault(key, value)
        from app.modules.agents.context.own_tools import keep_own_tools_out

        # Before anything loads a tool or builds a prompt from these lists.
        keep_own_tools_out(self)
        # Now, so tools that print source names find them in `tool_state` (`nameable_source_ids`).
        _ = self.named_sources
        # Now, so the artifacts tools find which files they may list in `tool_state` (`told_files_in`).
        _ = self.told_files

    @property
    def read_by_others(self) -> bool:
        """Whether people besides the person asking read this run's answer (`ChatExtension.read_by_others`),
        asked once per run. Such a run offers nothing of the person's own: see `named_sources` and `own_tools`."""
        if self._read_by_others is None:
            self._read_by_others = bool(get_chat_extension().read_by_others(self))
        return self._read_by_others

    def tool_credentials(self) -> ToolCredentials:
        """This request's ``ToolCredentials``: connector records resolved by handle at the
        effect boundary (P2.4a). Held here, never in ``tool_state``."""
        if self._credentials is None:
            from app.harness.credentials.service import credential_service_for
            from app.harness.credentials.tool_credentials import ToolCredentials

            self._credentials = ToolCredentials(
                credential_service_for(self.config_service),
                tenant=self.org_id,
                run_id=self.durable_run_id or self.run_id or self.conversation_id or "request",
                principal=self.user_id,
                credential_owner=self.credential_owner,
            )
        return self._credentials

    def resolved_secrets(self) -> SecretSet:
        """What this request's connections resolved so far: the effect boundary masks it exactly (SEC4)."""
        return EMPTY_SECRETS if self._credentials is None else self._credentials.resolved_secrets()

    async def close_credentials(self) -> int:
        """Revokes every handle this context issued; the next use fails at once."""
        if self._credentials is None:
            return 0
        return await self._credentials.close()
    @property
    def retrieval_ledger(self) -> Any:  # noqa: ANN401
        from app.agents.agent_loop.retrieval_ledger import RetrievalContextLedger

        if self._retrieval_ledger is None:
            self._retrieval_ledger = RetrievalContextLedger()
        return self._retrieval_ledger

    @property
    def usage_ledger(self) -> Any:  # noqa: ANN401
        from app.agents.agent_loop.protocol.run_usage import UsageLedger

        if self._usage_ledger is None:
            self._usage_ledger = UsageLedger()
        return self._usage_ledger

    def claim_run_usage_frame(self) -> bool:
        """True the first time it is called for this request: the `run_usage`
        frame is sent from every way a turn ends, but only once."""
        if self._run_usage_claimed:
            return False
        self._run_usage_claimed = True
        return True

    def citation_ref_to_url(self) -> dict[str, str] | None:
        """This request's citation refs and the URLs they stand for, read at
        call time: the mapper in `tool_state` can be replaced mid-request."""
        from app.agents.agent_loop.protocol.transcript_collector import request_refs

        return request_refs(self.tool_state)

    @property
    def named_sources(self) -> Any:  # noqa: ANN401
        """The knowledge sources this turn's model calls may name (`named_sources.NamedSources`), worked
        out once, on first use."""
        if self._named_sources is None:
            from app.modules.agents.context.named_sources import (
                NAMED_SOURCES_KEY,
                named_sources_for,
            )

            self._named_sources = named_sources_for(self)
            self.tool_state[NAMED_SOURCES_KEY] = self._named_sources
        return self._named_sources

    @property
    def told_files(self) -> Any:  # noqa: ANN401
        """The chat's files this turn's model calls are told about (`told_files.ToldFiles`), worked out once, on
        first use."""
        if self._told_files is None:
            from app.modules.agents.context.told_files import (
                TOLD_FILES_KEY,
                told_files_for,
            )

            self._told_files = told_files_for(self)
            self.tool_state[TOLD_FILES_KEY] = self._told_files
        return self._told_files

    def get_source_catalog(self) -> Any:
        """Return the per-request `SourceCatalog`, building it once on first use."""
        if self._source_catalog is None:
            from app.modules.agents.context.source_catalog import SourceCatalog

            self._source_catalog = SourceCatalog.from_state(self.tool_state, named=self.named_sources)
        return self._source_catalog

    def _seed_tool_state(self) -> dict[str, Any]:
        """Identity/service/config fields every PipesHub tool/action expects
        to find on `ChatState`. Deliberately does not seed the retrieval/
        citation accumulators the first tool call is responsible for
        creating (`final_results`, `tool_records`, ...) beyond their empty
        defaults, so `.setdefault()` never clobbers accumulated state on a
        second call into `_seed_tool_state`."""
        from app.utils.image_admission import (
            ImageAdmission,
            ImageBudget,
        )
        from app.utils.image_policy import resolve_image_policy

        # One budget instance, and one arbiter that composes it. The budget is
        # the conversation-wide ceiling every image source debits; the
        # admission adds the cap the model in use actually accepts, which is
        # far lower for Azure (10 per request) and Ollama (1) than the 50 the
        # ceiling allows. Resolved here rather than at each renderer so a
        # sub-agent on a different model gets its own — see
        # `resolve_image_policy`.
        image_budget = ImageBudget()

        return {
            "image_budget": image_budget,
            "image_admission": ImageAdmission(
                resolve_image_policy(
                    provider=self.llm_provider,
                    is_multimodal=self.is_multimodal_llm,
                ),
                budget=image_budget,
            ),
            "logger": self.logger,
            "llm": self.llm,
            "retrieval_service": self.retrieval_service,
            "graph_provider": self.graph_provider,
            "config_service": self.config_service,
            "blob_store": self.blob_store,
            "org_id": self.org_id,
            "invocation": self.invocation,
            "user_id": self.user_id,
            "artifact_owner_user_id": self.artifact_owner_user_id or self.user_id,
            "knowledge_user_id": self.knowledge_user_id or self.user_id,
            "service_agent": self.service_agent,
            "cache_principal_id": self.cache_principal_id or f"user:{self.user_id}",
            "user_email": self.user_email,
            "user_info": self.user_info,
            "org_info": self.org_info,
            "is_service_account": self.is_service_account,
            "send_user_info": self.send_user_info,
            "conversation_id": self.conversation_id,
            "harness_run_id": self.durable_run_id,
            "has_ui_client": self.has_ui_client,
            "agent_toolsets": self.agent_toolsets,
            "tool_to_toolset_map": self.tool_to_toolset_map,
            "toolset_configs": self.toolset_configs,
            "mcp_servers": self.mcp_servers,
            "mcp_server_configs": self.mcp_server_configs,
            "web_search_config": self.web_search_config,
            "has_knowledge": self.has_knowledge,
            "apps": self.apps,
            "kb": self.kb,
            "agent_knowledge": self.agent_knowledge,
            "agent_skills": self.agent_skills,
            "agent_owner_key": self.agent_owner_key,
            "connector_configs": self.connector_configs,
            "filters": self.filters,
            "has_sql_connector": self.has_sql_connector,
            "has_sql_knowledge": self.has_sql_knowledge,
            "has_slack_connector": self.has_slack_connector,
            "has_slack_knowledge": self.has_slack_knowledge,
            "has_code_connector": self.has_code_connector,
            "has_code_knowledge": self.has_code_knowledge,
            "is_multimodal_llm": self.is_multimodal_llm,
            "query": self.query,
            "enable_record_id_shortening": self.enable_record_id_shortening,
            # Mirrored so a tool can see the flag without reaching for the
            # context (`fetch.py` records render outcomes only when it is on).
            "include_retrieval_context": self.include_retrieval_context,
            # Tools that call a model themselves (grep-command generation) report into it.
            "usage_ledger": self.usage_ledger,
            "system_prompt": self.system_prompt,
            "instructions": self.instructions,
            "custom_instructions": self.custom_instructions,
            "project_instructions": self.project_instructions,
            "project_tools_selected": self.project_tools_selected,
            "timezone": self.timezone,
            "current_time": self.current_time,
            "admitted_on": self.admitted_on,
            "locale": self.locale,
            "previous_conversations": self.previous_conversations,
            **get_chat_extension().tool_state_fields(self.extensions),
            "final_results": [],
            "virtual_record_id_to_result": {},
            # Written by the knowledge tools that surface Record IDs without a
            # citation payload — see `remember_record_ids()` in chat_state.py.
            "known_record_ids": set(),
            "known_record_names": {},
            "known_node_names": {},
            "tool_records": [],
            "citation_ref_mapper": None,
            # TEMPORARY token-savings experiment — see `RecordIdShortener` in
            # `utils/chat_helpers.py`. Lazily created by `retrieval.py` on
            # first search call; resolved back to full ids in
            # `hooks/citations.py`'s `_FetchFullRecordTool`.
            "record_id_shortener": None,
            "all_tool_results": [],
            "web_records": [],
            "toolset_load_failures": self.toolset_load_failures,
            "toolset_misconfigurations": self.toolset_misconfigurations,
            # record_escalation stash — retrieval.py writes these after each
            # search call for observability/debugging.
            "fetch_coverage": {},
            "fetch_plan": None,
            # Convenience read — retrieval.py mirrors context.needs_whole_document
            # here so the tool does not need a direct context reference.
            "needs_whole_document": self.needs_whole_document,
            "mcp_tool_load_failures": self.mcp_tool_load_failures,
            "mcp_server_instructions": self.mcp_server_instructions,
        }


__all__ = ["AgentContext"]
