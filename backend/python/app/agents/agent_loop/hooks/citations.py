"""`CitationCollector` + `citation_tracking`: the retrieval-tool ->
citation-pipeline bridge described in the migration plan's Phase 3 "Special
Tool Categories" note and implemented here in Phase 5.

`retrieval.search_internal_knowledge` (via `BoundMethodTool.execute()` from
agent_loop_lib) already mutates `AgentContext.tool_state` in place —
`final_results` (appended), `virtual_record_id_to_result` (merged),
`tool_records` (deduped append), `citation_ref_mapper` (updated) — exactly
as it does for the legacy `ChatState` path, since `tool_state` IS a
`ChatState`-shaped dict (see `context.py`). `CitationCollector` is therefore
just a read-only, named view over those four fields for Phase 6's
`RespondPipeline` to consume, not a second accumulation mechanism.

The one piece of real work left for a hook: the dynamic `fetch_full_record`
tool should only be added once the model actually holds Record IDs it could
pass to it, but `PipesHubToolLoader.load()` runs once before any tool has
executed, so `fetch_full_record` is never in the initial `ToolRegistry`.
`citation_tracking` is the POST_TOOL_USE hook that registers a
`_FetchFullRecordTool` into the live registry the moment retrieval
populates `virtual_record_id_to_result` OR a navigational tool records IDs
in `known_record_ids`, mid-run — and grants the resulting tool NAME to
whichever `AgentSpec`(s) should be able to call it, since registering it on
the registry alone does not make it visible to any agent whose
`spec.tool_names` is an explicit (non-empty) grant (see `tool_schemas_for_turn`
in `agent/tool_loop.py`).

Under domain-agent composition (`domain_agents.py`), retrieval always runs
inside the `internal_exploration_agent` CHILD, never the top-level agent —
so the grant needs to reach two specs, not one: the child's own spec (so
IT can keep fetching full records across its remaining turns) and the
top-level/`root_agent_spec` (so the agent that delegated the search can
also fetch a full record directly once it has a Record ID, e.g. from the
child's summarized findings, without a second round-trip delegation just
to get more detail on something already found).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.agent_loop_lib.tools.base import (
    ParameterType,
    Tag,
    Tool,
    ToolOutput,
    ToolParameter,
)
from app.agent_loop_lib.tools.tags import TAG_EFFECT_READ
from app.agents.actions.util.tool_summaries import bullet_list
from app.agents.agent_loop.answer_rules import READ_RECORDS_IN_FULL_STATE_KEY
from app.agents.agent_loop.hooks._tool_naming import INTERNAL_SEARCH_TOOL_NAMES

if TYPE_CHECKING:
    from app.agent_loop_lib.agent.spec import AgentSpec
    from app.agent_loop_lib.hooks.middleware.context import ToolResultContext
    from app.agent_loop_lib.hooks.middleware.pipeline import Middleware, Next
    from app.agent_loop_lib.tools.registry import ToolRegistry
    from app.agents.agent_loop.context import AgentContext

from app.agents.actions.knowledge_graph.ops.fetch import (
    DEFAULT_FETCH_REASON as _DEFAULT_FETCH_REASON,
)
from app.agents.actions.knowledge_graph.ops.fetch import (
    FETCH_RECORD_TOOL_NAME as _FETCH_FULL_RECORD_TOOL_NAME,
)
from app.modules.agents.record_escalation.policy import (
    FULL_READ_SKIP,
    ONE_BLOCK_IS_NOT_ENOUGH,
)
from app.modules.retrieval.context.targeted import (
    focused_read_chars,
    targeted_retrieval_enabled,
)
from app.utils.render_budget import fetch_size_by_chars_enabled

# ---------------------------------------------------------------------------
# Shared description — used by _FetchFullRecordTool (agent-loop) and kept in
# sync with the langchain docstring in utils/fetch_full_record.py.
#
# Leads with the action, not a decision test: without a gate/judge backstop,
# a balanced "decide whether you need this" framing reads to the model as
# permission to conclude it already has enough — the cheaper path it is
# already biased toward. Naming the two fetch cases as directives ("call
# this before answering") and demoting the skip case to a single
# parenthetical after them keeps "don't fetch" a narrow, explicitly-marked
# exception instead of a co-equal third option.
#
# Still states illustrations rather than an exhaustive checklist: no
# enumeration covers every request shape, and a model matching against a
# checklist fails on anything the checklist missed ("summarize this", "what
# are the risks here"). The reasoning generalizes because it turns on what
# the ANSWER depends on, which the model can always evaluate for itself.
#
# The zero-content case follows the whole-document case because this tool is
# reachable from lookup/navigate/list_files (see `citation_tracking`), where
# the model holds an ID and no blocks.
# ---------------------------------------------------------------------------
_FETCH_FULL_RECORD_DESCRIPTION = (
    "Read one or more records end to end. Search gives you a few matching "
    "blocks per record; lookup_record/navigate/list_files give you an ID and "
    "metadata and no content at all; this gives you everything.\n"
    "Call this BEFORE answering whenever what you currently hold is "
    "incomplete for what the question needs:\n"
    "- The answer is a property of the whole document — a summary or "
    "overview, its risks/gaps/obligations/key points, a review or "
    "assessment, a comparison of documents, whether it mentions something "
    "anywhere, anything asking for all of something. A handful of blocks "
    "CANNOT support that answer, however relevant they look, because the "
    "parts you were not given are exactly what you would be implying are "
    "unimportant.\n"
    "- You hold no passage at all — the record came from lookup, navigation "
    "or listing, so you have its ID and metadata and nothing it says. Never "
    "infer content from a title.\n"
    "(Skip only when the exact fact needed — a date, a name, a number, a "
    "status, one clause — is already visible in a block you hold, or "
    "metadata alone settles the question outright, e.g. a ticket's status "
    "or assignee.)\n"
    "Those are illustrations, not a checklist — apply the same reasoning to "
    "whatever was actually asked.\n"
    "Pass every record_id you need in ONE call, taken from a candidate list, a "
    "'Record ID' field, or a record_id=/node_id= shown by navigation — use it "
    "exactly as shown (it may be a short label like 'R3') and never invent "
    "IDs. Large records return a continuation hint giving the start_block for "
    "the next slice."
)

# Only a request that can query a database hears about tables. The chat bridges set its SQL connectors before the
# first turn, so the description stays fixed for the request.
_ILLUSTRATIONS_END = "whatever was actually asked.\n"
_SQL_TABLE_CASE = (
    "A database table is the exception: fetching one gives its schema and the "
    "rows indexed for search, not necessarily all of its rows. Answer counts, "
    "lists, and values about it with a SQL query.\n"
)

# THOROUGH_RETRIEVAL's full-read policy swaps the skip case above; a test fails
# if the description's wording drifts away from `_SKIP_CASE`.
_SKIP_CASE = (
    "(Skip only when the exact fact needed — a date, a name, a number, a "
    "status, one clause — is already visible in a block you hold, or "
    "metadata alone settles the question outright, e.g. a ticket's status "
    "or assignee.)"
)
_FULL_READ_SKIP_CASE = f"(Skip only when {FULL_READ_SKIP}. {ONE_BLOCK_IS_NOT_ENOUGH})"

# TARGETED_RETRIEVAL: the fetch reads a part of a record when given a query.
def _focused_read_description() -> str:
    return (
        "\nTo read only the part you need, pass `query` naming it (a value, "
        "version, tag, name, field, setting, rule, status or date the search "
        "passages did not show): each record too long to read whole then shows "
        f"its blocks most relevant to that query, about {focused_read_chars():,} "
        "characters per record, instead of the whole record. Use it before "
        "answering a specific detail you have not seen stated, and instead of "
        "another broad search once you know which record holds the answer."
    )


_QUERY_DESCRIPTION = (
    "Optional. The detail you need from these records, in a few words (e.g. "
    "'docker image tag', 'retry limit setting'). Reads the most "
    "relevant part of each record instead of the whole record. Omit it to read "
    "records in full."
)


_MAX_BLOCKS_DESCRIPTION = (
    "Maximum number of blocks to return per record. Leave unset to use the "
    "server default. Set only when you need a smaller slice."
)
# Fixed per deployment (FETCH_SIZE_BY_CHARS), so the schema, and the prompt
# prefix a provider caches, is the same for every request.
_MAX_BLOCKS_BY_CHARS_DESCRIPTION = (
    "Leave unset. A read returns as much of each record as fits. Only when "
    "continuing a record from start_block may this limit how many blocks that "
    "call returns."
)


class CitationCollector:
    """Read-only view over the citation-related fields of `AgentContext.tool_state`."""

    def __init__(self, context: AgentContext) -> None:
        self._context = context

    @property
    def final_results(self) -> list[Any]:
        """The request's results, as its answer's citations read them: after the blocks a turn put back cited before
        its card (`parked_turn.CITED_BLOCKS`), which no read of this request returned, so this request's own block
        at the same address is the one a citation is made of."""
        from app.agents.agent_loop.parked_turn import CITED_BLOCKS

        results = self._context.tool_state.get("final_results") or []
        kept = self._context.tool_state.get(CITED_BLOCKS) or []
        return [*kept, *results] if kept else results

    @property
    def virtual_records(self) -> dict[str, Any]:
        return self._context.tool_state.get("virtual_record_id_to_result") or {}

    @property
    def tool_records(self) -> list[Any]:
        return self._context.tool_state.get("tool_records") or []

    @property
    def citation_ref_mapper(self) -> Any:  # noqa: ANN401
        return self._context.tool_state.get("citation_ref_mapper")

    @property
    def known_record_ids(self) -> set[str]:
        """Record IDs surfaced to the model by a knowledge tool that has no
        citation payload to contribute — `knowledgegraph.navigate`,
        `knowledgegraph.lookup_record`, `knowledgehub.list_files` (written
        via `remember_record_ids()`). Retrieval proves the same thing
        through `virtual_records`; without this, an agent that resolved an
        epic and walked its stories would hold Record IDs and have no tool
        able to read them."""
        ids = self._context.tool_state.get("known_record_ids")
        return ids if isinstance(ids, set) else set()

    @property
    def web_records(self) -> list[dict[str, Any]]:
        """Citation-ready web_search/fetch_url records, accumulated by
        `WebToolAdapter.execute()` (see `web_tool_adapter.py`) as each call
        completes — the web-tool analogue of `final_results`/`tool_records`
        above."""
        return self._context.tool_state.get("web_records") or []


class _FetchFullRecordTool(Tool):
    """Rebuilds the underlying `create_fetch_full_record_tool()` LangChain
    tool from `collector.virtual_records` fresh on every `execute()` call,
    rather than freezing the map at registration time — `retrieval.py`
    *replaces* (not mutates in place) `tool_state["virtual_record_id_to_result"]`
    on every call (`self.state[...] = {**existing, **new}`), so a later
    retrieval call within the same run would otherwise be invisible to a
    tool instance built once from the first snapshot.
    """

    _ACCEPTED_ARGS = ("record_ids", "reason", "start_block", "max_blocks")
    # Accepted only while TARGETED_RETRIEVAL is on, so the tool reads the same
    # as before when it is off.
    _FOCUSED_ARGS = ("query",)
    # Accepted only on a fixed-tool Private turn, whose compact schema offers it (`compact_prompt.py`).
    _PRIVATE_ARGS = ("mode",)

    def __init__(self, collector: CitationCollector, context: AgentContext) -> None:
        self._collector = collector
        self._context = context

    @property
    def name(self) -> str:
        return _FETCH_FULL_RECORD_TOOL_NAME

    def _focused_reads(self) -> bool:
        """Whether this request's fetch takes a `query`: TARGETED_RETRIEVAL on,
        and not under THOROUGH_RETRIEVAL's full-read policy, which reads the
        records an answer rests on whole."""
        return targeted_retrieval_enabled() and not self._context.tool_state.get(
            READ_RECORDS_IN_FULL_STATE_KEY,
        )

    @property
    def display_name(self) -> str | None:
        return "Read the full record"

    @property
    def short_description(self) -> str:
        return "Fetch the complete content of one or more records by ID"

    @property
    def description(self) -> str:
        # Fixed for the request (set by the chat bridge before the first
        # turn), so the schema stays inside the cached prefix.
        description = _FETCH_FULL_RECORD_DESCRIPTION
        if self._context.tool_state.get(READ_RECORDS_IN_FULL_STATE_KEY):
            description = description.replace(_SKIP_CASE, _FULL_READ_SKIP_CASE)
        if self._context.tool_state.get("allowed_sql_connector_ids"):
            description = description.replace(_ILLUSTRATIONS_END, _ILLUSTRATIONS_END + _SQL_TABLE_CASE, 1)
        if self._focused_reads():
            description += _focused_read_description()
        return description

    @property
    def path(self) -> str:
        return "/dynamic/dynamic/fetch_full_record"

    @property
    def tags(self) -> list[Tag]:
        # Reads records from the graph and blob store into this run's state.
        return [TAG_EFFECT_READ]

    @property
    def parameters(self) -> list[ToolParameter]:
        parameters = [
            ToolParameter(
                name="record_ids",
                type=ParameterType.ARRAY,
                description=(
                    "Record IDs to fetch — use the exact Record ID values shown in the "
                    "candidate list or context metadata (may be short labels like 'R1', "
                    "'R2'). Do NOT invent IDs."
                ),
                required=True,
                items={"type": "string"},
            ),
            ToolParameter(
                name="reason",
                type=ParameterType.STRING,
                description="Brief explanation of why the full records are needed",
                required=False,
                default=_DEFAULT_FETCH_REASON,
            ),
            ToolParameter(
                name="start_block",
                type=ParameterType.INTEGER,
                description=(
                    "Block index to start from (inclusive). Use the value from a previous "
                    "truncation hint to continue reading a large record. Default 0. "
                    "A continuation reads one record at a time: when it is above 0, pass "
                    "exactly one record_id — such a call naming several is rejected. "
                    "Leaving it 0 (or unset) keeps the normal one-call multi-record read."
                ),
                required=False,
                default=0,
            ),
            ToolParameter(
                name="max_blocks",
                type=ParameterType.INTEGER,
                description=(
                    _MAX_BLOCKS_BY_CHARS_DESCRIPTION
                    if fetch_size_by_chars_enabled() else _MAX_BLOCKS_DESCRIPTION
                ),
                required=False,
            ),
        ]
        if self._focused_reads():
            parameters.append(ToolParameter(
                name="query",
                type=ParameterType.STRING,
                description=_QUERY_DESCRIPTION,
                required=False,
            ))
        return parameters

    def validate(self, kwargs: dict[str, Any]) -> None:
        return

    def summarize_args(self, args: dict[str, Any]) -> str | None:
        """The records about to be read, by the names this conversation was already shown. None when it was shown
        none of them: the summarizer then counts them."""
        from app.agents.agent_loop.private_turn import record_ids_for_refs
        from app.utils.chat_helpers import get_record_id_shortener_if_enabled

        record_ids = args.get("record_ids")
        if isinstance(record_ids, str):
            record_ids = [record_ids]
        known = self._context.tool_state.get("known_record_names")
        if not isinstance(record_ids, list) or not isinstance(known, dict):
            return None
        shortener = get_record_id_shortener_if_enabled(self._context.tool_state)
        # Resolved as the fetch itself does it: two ids of one record are one document.
        ids = [shortener.resolve(rid) if shortener is not None else rid for rid in map(str, record_ids)]
        resolved, _ = record_ids_for_refs(self._context, ids)
        full_ids = list(dict.fromkeys(resolved))
        names = [" ".join(str(name).split()) for rid in full_ids if (name := known.get(rid))]
        if not names:
            return None
        count = len(full_ids)
        return f"Fetching {count} document{'s' if count != 1 else ''}\n{bullet_list(names, total=count)}"

    @staticmethod
    def _coerce_start_block(raw: Any) -> int:  # noqa: ANN401
        """`start_block` is model input. A float or a numeric string is an
        honest mistake and is accepted; anything else is a tool error rather
        than a traceback, and a negative offset means the beginning."""
        if raw is None or raw == "":
            return 0
        try:
            return max(0, int(float(raw)))
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(
                f"start_block must be a whole number, got {raw!r}."
            ) from exc

    def _live_virtual_records(self) -> dict[str, Any]:
        """The mapping `_fetch_multiple_records_impl` writes downloaded records
        back into, so it must be the object in `tool_state` and NOT
        `CitationCollector.virtual_records`, whose `or {}` returns a throwaway
        dict while the map is empty — losing the write-back and re-downloading
        on every repeat fetch.

        Records persisting here skip the ACL re-check a fresh id gets; safe
        because `tool_state` is per HTTP request, hence per user.
        """
        state = self._context.tool_state
        records = state.get("virtual_record_id_to_result")
        if not isinstance(records, dict):
            records = {}
            state["virtual_record_id_to_result"] = records
        return records

    async def execute(self, **kwargs: Any) -> ToolOutput:  # noqa: ANN401
        from app.agents.agent_loop.private_turn import fixed_tool_turn
        from app.harness.knowledge.knowledge_service import (
            FetchRequest,
            KnowledgeCall,
            KnowledgeService,
            backends_of,
        )

        # Not forwarded as `**kwargs`: a model sending `record_id=` (singular)
        # must get a correctable error, not a silent empty fetch.
        accepted = (
            (*self._ACCEPTED_ARGS, *self._FOCUSED_ARGS)
            if self._focused_reads() else self._ACCEPTED_ARGS
        )
        if fixed_tool_turn(self._context):
            accepted = (*accepted, *self._PRIVATE_ARGS)
        unexpected = sorted(set(kwargs) - set(accepted))
        if unexpected:
            return ToolOutput(
                success=False,
                error=(
                    f"Unexpected argument(s): {', '.join(unexpected)}. "
                    f"Accepted: {', '.join(accepted)}."
                ),
            )
        query = kwargs.get("query")
        if query is not None and not isinstance(query, str):
            return ToolOutput(success=False, error="query must be a short text naming the detail you need.")
        mode = kwargs.get("mode")
        if mode not in (None, "", "full"):
            return ToolOutput(success=False, error='mode must be "full" or left out.')

        record_ids = kwargs.get("record_ids") or []
        if isinstance(record_ids, str):
            record_ids = [record_ids]

        try:
            start_block = self._coerce_start_block(kwargs.get("start_block"))
        except ValueError as exc:
            return ToolOutput(success=False, error=str(exc))

        groups: list[tuple[list[str], int]] = [(list(record_ids), start_block)]
        if start_block > 0 and len(record_ids) > 1:
            from app import edition_services

            planned = edition_services.split_record_continuation(
                list(record_ids), start_block, self._context.tool_state
            )
            if planned is None:
                return ToolOutput(
                    success=False,
                    error=(
                        "start_block continues one record at a time — it would be applied "
                        f"to all {len(record_ids)} ids. Call again with a single record_id "
                        "(the one named in the truncation hint) plus its start_block."
                    ),
                )
            groups = [(ids, start) for ids, start in planned if ids]

        # Through the stateless knowledge service (C3.17), as the run's principal and scope, into its citation state.
        self._live_virtual_records()
        state = self._context.tool_state
        outputs = [
            await KnowledgeService(backends_of(self._context)).fetch(
                KnowledgeCall.from_context(self._context),
                FetchRequest(
                    record_ids=ids,
                    reason=kwargs.get("reason") or _DEFAULT_FETCH_REASON,
                    start_block=start,
                    max_blocks=kwargs.get("max_blocks"),
                    # A group read from the beginning was not sent an offset.
                    start_block_sent=kwargs.get("start_block") not in (None, "") and start == start_block,
                    query=query,
                    whole_record=mode == "full",
                ),
            )
            for ids, start in groups
        ]
        self._context.full_records_fetched.update(state.get("full_records_fetched") or ())
        return outputs[0] if len(outputs) == 1 else _joined(outputs)


def _joined(outputs: list[ToolOutput]) -> ToolOutput:
    """One fetch's outputs read as several groups, as one result: every group's text and sources, in order."""
    failed = [o for o in outputs if not o.success]
    if len(failed) == len(outputs):
        return failed[0]
    parts = [o.data if isinstance(o.data, str) else str(o.data) for o in outputs if o.success and o.data is not None]
    parts += [f"[{o.error}]" for o in failed if o.error]
    return ToolOutput(
        success=True, data="\n\n".join(parts), sources=[s for o in outputs for s in o.sources]
    )


def _grant(spec: "AgentSpec | None", *, require_internal_search_reference: bool) -> None:
    """Appends `_FETCH_FULL_RECORD_TOOL_NAME` onto `spec.tool_names` if it
    isn't there already. `tool_schemas_for_turn` (`agent/tool_loop.py`)
    resolves `registry.schemas(spec.tool_names or None)` every turn when no
    toolset groups are registered (true for the PipesHub loader) — `None`
    means "all registered names", so a non-empty explicit grant would
    otherwise permanently hide a tool registered after spec construction.
    A spec with an EMPTY `tool_names` already sees every registered tool
    (including this one) without needing the append.

    `require_internal_search_reference` gates the grant to `root_agent_spec`
    (see `citation_tracking` below): only an agent whose OWN grant already
    references the internal-search surface — i.e. the one that actually
    delegated to/called it — should also get direct fetch-full-record
    access. Without this guard, an unrelated top-level spec (e.g. deep
    mode's `OrchestratorLoop`, whose grant is deliberately restricted to
    four coordination tools — see `factory.py`) would leak a tool it has
    no business calling."""
    if spec is None or not spec.tool_names:
        return
    if _FETCH_FULL_RECORD_TOOL_NAME in spec.tool_names:
        return
    if require_internal_search_reference and not (set(spec.tool_names) & INTERNAL_SEARCH_TOOL_NAMES):
        return
    spec.tool_names.append(_FETCH_FULL_RECORD_TOOL_NAME)


def citation_tracking(
    context: AgentContext, collector: CitationCollector
) -> "Middleware[ToolResultContext]":
    """POST_TOOL_USE hook: registers `_FetchFullRecordTool` once the model
    holds Record IDs it could pass to it, and (re-)grants its tool name
    every call thereafter — deliberately not scoped to any tool's path,
    since checking the shared `tool_state` dict after every call is
    equivalent and stays correct as more tools surface records.

    Two things prove the model holds IDs: `collector.virtual_records`
    (retrieval, attachments) and `collector.known_record_ids` (navigate,
    lookup_record, list_files). The second is what makes hierarchy walking
    useful — the underlying impl resolves any accessible Record ID from the
    graph and blob store, not just ones a search produced
    (`_fetch_multiple_records_impl` in `utils/fetch_full_record.py`)."""

    async def _middleware(ctx: ToolResultContext, next_fn: "Next") -> None:
        await next_fn()

        run_scope = ctx.scope.turn.run if ctx.scope is not None else None
        registry = run_scope.runtime.tool_registry if run_scope is not None else None
        if registry is None:
            return

        if not collector.virtual_records and not collector.known_record_ids:
            return

        # Idempotent: two concurrent tool calls in the same gathered wave
        # can both reach this point believing the tool isn't registered
        # yet. A plain check-then-`register_tool` would raise
        # `DuplicateToolNameError` on the losing side and abort ITS OWN
        # `_grant` calls below — `register_tool_if_absent` never raises
        # for "already registered", so both sides always reach `_grant`.
        registry.register_tool_if_absent(_FetchFullRecordTool(collector, context))

        # The immediate caller (typically the `internal_exploration_agent`
        # child under composition, or the top-level agent itself in flat
        # mode) always gets it — this is who just proved it has records to
        # fetch more of. The request's `root_agent_spec` gets it too, so
        # the agent that DELEGATED the search can also fetch a full record
        # directly on a later turn — see module docstring.
        if run_scope is not None:
            _grant(run_scope.spec, require_internal_search_reference=False)
            if getattr(run_scope, "visible_tools", None) is not None:
                run_scope.visible_tools.add(_FETCH_FULL_RECORD_TOOL_NAME)
        _grant(context.root_agent_spec, require_internal_search_reference=True)

    return _middleware


def full_record_reader(context: AgentContext, registry: ToolRegistry) -> Tool | None:
    """The run's `fetch_record` tool for a delegate that is not an `AgentSpec` (an engine run), when
    the run has internal search: the same gate `_grant` applies to the root agent."""
    if not any(registry.has(name) for name in INTERNAL_SEARCH_TOOL_NAMES):
        return None
    return _FetchFullRecordTool(CitationCollector(context), context)


def register_fetch_full_record(context: AgentContext, registry: object) -> None:
    """Register ``_FetchFullRecordTool`` on ``registry`` without granting it to any spec."""
    registry.register_tool_if_absent(_FetchFullRecordTool(CitationCollector(context), context))  # type: ignore[attr-defined]


def ensure_fetch_full_record_available(
    context: AgentContext,
    *,
    run_scope: object | None = None,
    registry: object | None = None,
) -> None:
    """Register ``_FetchFullRecordTool`` and grant it — callable outside POST_TOOL_USE.

    ``citation_tracking`` handles this reactively (after a tool call), but
    ``attachment_rehydration`` needs the tool available BEFORE the model's
    first action on a follow-up turn.  This function extracts the shared
    registration + grant logic so both call sites stay in sync.

    ``run_scope`` and ``registry`` are optional — if omitted the caller is
    responsible for ensuring the tool is visible (e.g. via ``_grant``
    directly).  When provided they mirror ``citation_tracking``'s behaviour.
    """
    if registry is not None:
        register_fetch_full_record(context, registry)
    if run_scope is not None and hasattr(run_scope, "spec"):
        _grant(run_scope.spec, require_internal_search_reference=False)
    _grant(context.root_agent_spec, require_internal_search_reference=False)


__all__ = [
    "CitationCollector",
    "citation_tracking",
    "ensure_fetch_full_record_available",
    "full_record_reader",
    "register_fetch_full_record",
]
