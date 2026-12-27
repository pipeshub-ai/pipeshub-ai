"""Domain-agent catalog: PipesHub's scoped sub-agents, exposed as tools.

Instead of granting the top-level agent every registered tool schema (30+
per turn), each capability domain becomes ONE `AgentTool` — an entire
ReAct `Agent` (same `agent_loop_lib.Agent` loop, just a narrower
`AgentSpec`) callable like any other tool. The top-level agent reasons
over a handful of high-level delegates plus whatever residual tools no
domain claimed; each child reasons over only its own domain's tools.

Design:

- `DomainAgentDefinition` is pure data (which tools a domain claims, how
  the delegate is described to the calling model, which OTHER domain
  agents it may itself call). Adding a domain = adding one entry to
  `DOMAIN_AGENT_DEFINITIONS`; nothing in `plan_domain_agents()`,
  `register_domain_agents()`, or `PipesHubAgentFactory` changes
  (open/closed).
- Claiming tools off the request's already-loaded `ToolRegistry` is split
  from actually building/registering agents (`plan_domain_agents()` vs.
  `register_domain_agents()`) so callers that need to know the FINAL
  top-level tool grant before a runtime/loop exists (the quick-mode
  planner, see `factory.py`) can do so without any registry mutation, and
  callers that already have a runtime (deep mode's spawn machinery, the
  eventual registration step) can build off that same decision instead of
  re-deriving it. Availability falls out naturally either way: a request
  with no web-search provider configured never loads `web_search`, so no
  `web_agent` is planned and the definition is silently skipped — same for
  `internal_exploration_agent` when no knowledge node is attached (no
  `knowledgegraph` tools load, so nothing is claimed). This IS
  the availability contract for both delegates — no separate gating check
  exists or should be added elsewhere; see `test_domain_agents.py`'s
  `TestAvailabilityGating` for the tests that pin it down.
- Children run through `AgentTool.handle()` → `AgentRuntime.run_child()`
  on the SAME runtime — the shared hook kernel (citations, result
  accumulation, SSE status) and event emitter see child tool calls
  exactly as they see top-level ones, and `RunContext.spawn_depth`
  guards recursion (coding_agent → web_agent is depth 2 of 3).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from app.agent_loop_lib.agent.loops import ReActLoop
from app.agent_loop_lib.agent.spec import AgentSpec, ModelSpec
from app.agent_loop_lib.tools.builtin.coordination.agent_tool import AgentTool
from app.agent_loop_lib.tools.errors import DuplicateToolNameError, DuplicateToolPathError
from app.agents.agent_loop.answer_rules import multi_step_answer_rules
from app.agents.agent_loop.search_query_guidance import keyword_search_query_rule
from app.agents.agent_loop.sub_agent_prompt import build_sub_agent_prompt
from app.utils.logging_fields import log_event
from app.modules.agents.chat_extension import get_chat_extension

if TYPE_CHECKING:
    from app.agent_loop_lib.runtime.runtime import AgentRuntime
    from app.agent_loop_lib.tools.registry import ToolRegistry
    from app.agents.agent_loop.context import AgentContext

logger = logging.getLogger(__name__)

# Matches OrchestratorLoop's sub-agent cap: enough turns for a multi-step
# task plus a retry or two, low enough that a flailing child can't dominate
# the request's latency budget.
_DEFAULT_CHILD_MAX_TURNS = 8

# `internal_exploration_agent` needs more room than the other domains: it
# is expected to fan out across several connectors, re-formulate a thin
# query, browse via `knowledgehub`, and fetch full records before
# concluding — a single-digit budget cuts that iteration short.
_EXPLORATION_MAX_TURNS = 12

_EXPLORATION_PLAYBOOK = """\
## Exploration Playbook

You are an ITERATIVE explorer, not a single-shot search box. Keep searching, \
browsing, and fetching until the goal is genuinely satisfied or you have \
exhausted reasonable avenues — do not stop after one empty or thin result.

### Turn 1 — fan out in parallel
- If the goal does not name a specific connector or source, issue ALL of \
these in the SAME turn: one broad search across every source (omit \
`connector_ids`) PLUS one scoped search per source listed below that looks \
relevant to the topic. Independent tool calls issued in one turn run \
concurrently — use that instead of searching sources one at a time across \
turns.
- If the goal DOES name a connector/source, search that one first — but \
still fan out to the others in parallel on a later turn if those results \
are thin.
- If your source list has only ONE connector, also issue a broad search \
(omit `connector_ids` entirely) in that same turn — a single-connector \
inventory does not mean other indexed sources don't exist; the broad call \
catches anything outside that one listed source.

### Iterate when results are thin
- An empty or thin result is a signal to try again, not to conclude "not \
found": reformulate the query (synonyms, broader/narrower terms, different \
phrasing), try `knowledgegraph__navigate(node_id="...")` to browse by \
structure when a keyword search comes up empty, and widen scope to sources \
you did not search on turn 1.

### Navigate when search is insufficient
When a result is a container — an epic, a project, a parent page — its \
sub-items hold the answer to "what is the status of X" or "what is in X". \
Call `knowledgegraph__navigate(node_id="<Record ID>")` to list children \
and linked records, then fetch the ones that matter. Navigate also shows \
that record's own fields (for a ticket: status, assignee, priority).

For a question that needs an overview across a hierarchy rather than one \
node — "what's the status of the SaaS launch", "what's under this \
project" — pass `depth=2` (or `depth=3` for one more level) to \
`navigate()` instead of walking down one level per call: it returns the \
node's children AND their own children, each with condensed status/\
assignee/priority, in a single call.

`navigate()` defaults to 50 children per page (up to 100 with `limit=100`) \
— for most nodes this is every child in one call, so only pass `page=2`, \
`page=3`, etc. when the output's `Next:` line actually says more exist. \
Don't pre-emptively paginate.

### Reporting Record IDs for follow-up
When you return your final answer, if a specific record was central to the \
goal but you did NOT fetch its full content, mention its exact Record ID \
value (as shown — it may be a short label like "R3") inline next to that \
finding so the calling agent can fetch it directly.

### Stop condition
- Stop once the goal is genuinely satisfied — do not keep searching forever.
- Before stopping, call `knowledgegraph__fetch_record` on any central, \
relevant record you still hold only as fragments — unless the exact fact \
the goal needs is already visible in a block you hold. Fragments that look \
plausible are NOT enough when the goal needs what the document says as a \
whole (a summary, whether something appears anywhere, a comparison, a full \
listing): a handful of blocks cannot support that answer, however relevant \
they look.
- Only report "not found" after you have fanned out across every listed \
source AND tried at least one reformulated query.
"""

# Exploration agent always has knowledgegraph__fetch_record in its tool_names.
# Embed policy_text() here (the canonical single source) rather than re-stating
# the guidance inline — this is the ONLY place the fetch-record policy appears
# for the exploration agent; main agent gets it from prompt_builder.py.
def _fetch_record_policy_for_exploration() -> str:
    from app.modules.agents.record_escalation.policy import policy_text
    return "\n\n" + policy_text("knowledgegraph__fetch_record")


def _internal_exploration_instructions(
    context: "AgentContext | None", tool_names: list[str] | None = None
) -> str | None:
    """Per-request connector inventory + the fan-out/iteration playbook
    above, appended to `internal_exploration_agent`'s child prompt via
    `DomainAgentDefinition.instructions_factory`. Built from
    `context.agent_knowledge`/`context.connector_configs` — the same
    source the parent-facing routing rules use — so the child sees the
    identical per-request source list the parent prompt does.

    Always returns AT LEAST the generic playbook — a request with no
    resolved connector inventory still gets the fan-out/iteration/fetch-
    policy guidance; only the per-request source table on top of it is
    conditional. Returning `None` here would silently drop ALL exploration
    guidance, not just the connector list.

    Note: the full-record fetch policy (policy_text()) is the canonical
    single source for that guidance — it is appended here rather than
    duplicated in _EXPLORATION_PLAYBOOK's prose."""
    fetch_policy = _fetch_record_policy_for_exploration()
    base = _EXPLORATION_PLAYBOOK + fetch_policy
    query_rule = keyword_search_query_rule("knowledgegraph__search")
    if query_rule:
        base += f"\n\n{query_rule}"
    # The explorer runs the chained lookups a multi-step question needs, so it
    # gets the rules as well as the parent that writes the answer.
    multi_step = multi_step_answer_rules()
    if multi_step:
        base += f"\n\n{multi_step}"
    if context is None or not context.agent_knowledge:
        return base
    # Without `tool_names` every `granted(...)` lookup in the catalog returns
    # None, which drops the fetch_record bullet and the code-graph guidance from
    # the child's own prompt while leaving "navigate the record group" intact.
    source_table = context.get_source_catalog().render(tool_names=tool_names)
    if not source_table:
        return base
    return f"{base}\n{source_table}"


@dataclass(frozen=True)
class DomainAgentDefinition:
    """Declarative description of one domain agent. Pure data — claiming
    lives in `plan_domain_agents()`; spec construction and registration
    live in `register_domain_agents()`."""

    name: str
    """LLM-facing tool name of the delegate, e.g. ``"coding_agent"``."""

    domain: str
    """Human label used in the child's system prompt ("web", "coding", ...)."""

    description: str
    """Tool description shown to the CALLING agent — this is the only thing
    the parent model sees, so it must say what to delegate and what comes back."""

    app_names: frozenset[str] = frozenset()
    """Claim every registered tool whose `Tool.app_name` is in this set."""

    tool_names: frozenset[str] = frozenset()
    """Claim these exact registered tool names (for tools whose `app_name`
    is shared with unrelated tools, e.g. the synthetic ``"dynamic"`` bucket)."""

    needs_tool: str | None = None
    """The tool this domain's description promises: without it registered the
    domain is not built, and its other tools stay with the top-level agent."""

    delegate_agents: tuple[str, ...] = ()
    """Names of OTHER domain agents this agent may call as tools — wired
    only when the referenced agent was actually built for this request."""

    extra_instructions: str | None = None
    """Static text appended to the child's system prompt, same for every
    request. For per-request text (e.g. a connector inventory that
    differs by org/agent), use `instructions_factory` instead — the two
    compose (both are appended) rather than one overriding the other."""

    instructions_factory: (
        Callable[["AgentContext | None", list[str]], str | None] | None
    ) = None
    """Optional per-request instructions builder, called with this
    request's `AgentContext` and the child's granted tool names at
    registration time (see
    `register_domain_agents()`). Returns `None` to add nothing — lets a
    domain (e.g. `internal_exploration_agent`) see request-scoped data
    (connector inventory, knowledge sources) that a static
    `extra_instructions` string cannot, without `plan_domain_agents()`/
    `register_domain_agents()` themselves needing to know anything
    domain-specific (open/closed: adding this to a new domain later means
    adding one function, not touching this module's control flow)."""

    reads_code: bool = False
    """Granted the code-graph tools (`register_domain_agents(code_tool_names=...)`).
    Only domains whose work reads repository code get them; the rest paid
    their schemas on every turn for nothing (A-11)."""

    reads_entities: bool = False
    """Granted the named-entity and typed-value tools
    (`register_domain_agents(entity_tool_names=...)`), shared and never claimed:
    the parent keeps them for the questions it answers itself."""

    max_turns: int = _DEFAULT_CHILD_MAX_TURNS

    model: str | None = None
    """Optional per-domain model tier override — `None` (default) inherits
    the request's own `model_name` (`register_domain_agents(model_name=...)`),
    same as every domain got before this field existed. Set this for a
    domain whose work reliably needs LESS capability than the rest of the
    request (e.g. a domain making one lookup call) or MORE
    (a domain doing multi-step synthesis) — the override applies to the
    domain's OWN `AgentSpec`, so it takes effect whether that domain is
    reached via static composition, `spawn_agent`'s direct-AgentTool
    dispatch, or the generic spawn wrapper calling it as a tool (all three
    ultimately run THIS spec — see `AgentTool.handle()`/`run_spawned_child`).
    Keeps `provider` fixed to the request's own provider: this is a tier
    swap within one provider's model family, not a cross-provider switch."""

    share_parent_results: bool = False
    """When True, `register_domain_agents()` builds this domain's
    `AgentTool` with `share_parent_results=True` (see that class's
    docstring): the calling agent's own tool results from its current leg
    of work are deterministically appended to the child's goal and staged
    as a file for its sandbox, instead of relying on the calling model to
    paste data into the goal text itself. Only meaningful for a domain
    whose children can consume arbitrary prior tool output as data —
    `coding_agent` is the only current user."""

    result_note: str | None = None
    """Passed to `AgentTool(result_note=...)`: appended verbatim to the
    child's successful output before the calling agent sees it. Use for
    presentation rules that MUST survive a very large parent context —
    a rule in the parent's system prompt ("don't summarize the delegate's
    answer") sits hundreds of thousands of tokens away from the result it
    governs and gets ignored; the same rule inline at the end of the tool
    result does not (see `AgentTool`'s class docstring)."""


# Appended to every successful `internal_exploration_agent` result (see
# `DomainAgentDefinition.result_note`). Lives here, adjacent to the data,
# because the equivalent rule in the parent's system prompt was measurably
# ignored on large-context requests: the parent condensed a multi-page
# evidence pack into one paragraph despite "do NOT condense" in its prompt.
#
# Deliberately does NOT forbid summarizing: when the user explicitly asks
# for a "quick"/"concise" answer, an absolute "never condense" rule loses
# to the user's own request and the model then discards the whole note —
# including the parts about concrete facts and citations. Requiring
# concreteness and citations AT ANY LENGTH is the invariant that holds
# whether the user wanted a one-paragraph summary or the full detail.
#
# Wording is intentionally descriptive, never imperative: this block ships
# INSIDE a tool result, which is exactly where provider prompt-injection
# shields look for instruction-like text. The original "[SYSTEM NOTE ...]"
# header tripped Azure OpenAI's jailbreak filter immediately; the V2
# "Guidance for using the findings above ... Rules: - **Match...**"
# rewrite still contained imperative bullets and "Do NOT" directives that
# triggered the same filter in `planExecute` mode, where this tool result
# sits in the top-level LLM context alongside injected phase-instruction
# user messages (a combination dense enough to cross the filter threshold,
# even though deep mode — where the result stays in a child agent's leaner
# context — was fine). This V3 text conveys the same semantics as a
# description of what the answer should look like, avoiding patterns the
# filter watches for: "Rules:", bold imperatives, "Do NOT", and anything
# that reads like system instructions overriding the model's behavior.
_EXPLORATION_RESULT_NOTE = """\

About these findings:
These findings are the evidence base for the final answer. The answer \
should match the depth the user asked for — comprehensive when they want \
full detail, concise when they asked for brevity. At any length, it \
should carry the specific facts from these findings (figures, metrics, \
names, dates, direct quotes) rather than vague paraphrases. For example, \
keep "seats grew ~9x year-over-year" rather than replacing it with \
"strong growth in seats." Citation markers and record links from these \
findings belong in the answer next to the facts they support, exactly as \
given. All findings relevant to the user's question should be included; \
only clearly irrelevant material should be left out."""

# Appended to every successful `web_agent` result (see `_EXPLORATION_RESULT_
# NOTE` above for why this lives inline rather than in the parent's system
# prompt, and for the descriptive-not-imperative wording constraint). The
# child's own `web_search`/`fetch_url` calls go through `WebToolAdapter`,
# which already leaves a `url/Citation ID:` marker beside each block — this
# note only asks the parent to carry those markers through unchanged.
_WEB_RESULT_NOTE = """\

About these findings:
Source links and citation markers from this web research belong in the \
final answer next to the facts they support, exactly as given, rather than \
condensed into an uncited summary."""

DOMAIN_AGENT_DEFINITIONS: tuple[DomainAgentDefinition, ...] = (
    DomainAgentDefinition(
        name="web_agent",
        domain="web research",
        description=(
            "Delegate public-web research to a focused sub-agent that can search "
            "the web and fetch/read specific URLs. Give it ONE self-contained "
            "research question (include all context it needs — it cannot see this "
            "conversation). Returns a synthesized answer with source links."
        ),
        tool_names=frozenset({"dynamic__web_search", "dynamic__fetch_url"}),
        result_note=_WEB_RESULT_NOTE,
    ),
    DomainAgentDefinition(
        name="coding_agent",
        domain="coding",
        reads_code=True,
        description=(
            "Delegate a coding task to a focused sub-agent that writes and runs "
            "code in a sandbox, installs packages, and reads files it produced. "
            "Use for computation, data analysis/transformation, chart or file "
            "generation. It can also generate AI images (via its own "
            "image-generation tool) and combine them into documents/decks. Give "
            "it ONE self-contained goal stating exactly what to "
            "compute or produce and what the expected output looks like — tool "
            "results YOU already gathered this turn are shared with it "
            "automatically (inline and as a file), so you do NOT need to paste "
            "large data into the goal yourself. It has NO credentials and cannot "
            "reach any connected or authenticated system (Jira, Slack, "
            "Confluence, Google, internal knowledge, databases, ...) — always "
            "fetch that data with the real tools FIRST, then delegate only the "
            "computation/file-generation step to this agent; never delegate data "
            "RETRIEVAL from a connected system to it. Returns the final result "
            "and paths of files it generated. A file the user names by a path "
            "(wiki/plan.md, data/clean.csv) belongs in this chat's workspace at "
            "that path: say so in the goal (write it under $WORKSPACE_DIR at "
            "exactly that path); $OUTPUT_DIR only attaches a file to the reply."
        ),
        tool_names=frozenset({
            "run_code", "install_packages", "read_sandbox_file",
            # Real AI image generation belongs with the domain that owns
            # file/asset generation: a goal like "generate 7 images then
            # build a deck from them" must not be answerable only by
            # hand-drawing PIL shapes because the child can't see the
            # image_generator tool the top level kept.
            "image_generator__generate_image",
        }),
        # No sandbox, no run_code: the image tool alone must not offer code runs and files.
        needs_tool="run_code",
        delegate_agents=("web_agent",),
        share_parent_results=True,
        extra_instructions=(
            "For pictures/illustrations (photos, scenes, objects, people, "
            "places), ALWAYS use the image_generator__generate_image tool — do "
            "NOT draw them programmatically with PIL/matplotlib shapes. "
            "Generated images are saved as artifacts automatically; pass their "
            "file names into run_code's input_artifacts to embed them in a "
            "document/presentation. Draw with code only for charts/graphs of "
            "data. run_code always sets $OUTPUT_DIR — write ONLY the final "
            "deliverable(s) there and they are attached to the response "
            "automatically as downloadable artifacts; never re-run code to "
            "\"attach\" or \"provide\" a file already written there. Notes, "
            "data and files you or the user will come back to in a later turn go "
            "under $WORKSPACE_DIR when run_code's description says it is the "
            "chat's workspace (they are kept there, not attached); a file the user "
            "names by a workspace path goes at that path there. Anything else "
            "(intermediates, page renders, scratch data) stays inside the sandbox."
        ),
    ),
    DomainAgentDefinition(
        name="internal_exploration_agent",
        domain="internal knowledge exploration",
        reads_code=True,
        reads_entities=True,
        description=(
            "Delegate exploration of the organization's internal knowledge to a "
            "sub-agent that iteratively searches, browses, and fetches records "
            "until it has actually satisfied the goal — not a single lookup. It "
            "decides for itself whether to search one connector, fan out across "
            "several in parallel, or search everything, and keeps refining its "
            "queries when results are thin instead of giving up early. Give it "
            "ONE self-contained goal (include names, dates, and identifiers it "
            "needs; name a specific connector/source only if you already know "
            "it's the right one — otherwise let it decide). Returns DETAILED, "
            "COMPREHENSIVE findings — full document text, complete ticket "
            "bodies, all fields, with citations. Build your answer from those "
            "findings at the depth the user asked for, always keeping their "
            "specific facts, figures, and citations — never reduce them to a "
            "vague, uncited paraphrase."
        ),
        tool_names=frozenset({
            "knowledgegraph__search",
            "knowledgegraph__list_files",
            "knowledgegraph__fetch_record",
            "knowledgegraph__find_records_by_person",
            # In place of find_records_by_person when record query is on; only one is registered.
            "knowledgegraph__find_records",
        }),
        instructions_factory=_internal_exploration_instructions,
        max_turns=_EXPLORATION_MAX_TURNS,
        result_note=_EXPLORATION_RESULT_NOTE,
    ),
    # No calculator or calendar domain: they never ran (toolset tools did not
    # expose `app_name`), and their tools stay on the top-level agent until
    # there is a measured reason to delegate them.
)


@dataclass(frozen=True)
class DomainAgentPlan:
    """The pure OUTCOME of claiming tools off a `ToolRegistry`: which
    domain agents WOULD be built and what the resulting top-level tool
    grant would be, computed with zero side effects — no `AgentSpec`, no
    `AgentTool`, no registry mutation. Callers that need to know the final
    top-level names before a runtime/loop exists (`factory.py`'s
    quick-mode planner, which must be steered with the SAME names the
    executing agent will end up with) can use `top_level_names` directly;
    `register_domain_agents()` later replays `claims`/`agent_names`
    unchanged to actually build things."""

    definitions: tuple[DomainAgentDefinition, ...]
    registered_names: tuple[str, ...]
    """Every tool name registered on the `ToolRegistry` this plan was
    computed from, at planning time — the residual grant is derived from
    this snapshot, not a live registry read, so it stays valid even after
    `register_domain_agents()` has added `AgentTool`s to that same registry."""
    claims: dict[str, list[str]] = field(default_factory=dict)
    """`{definition.name: [claimed tool names]}` for domains that claimed
    at least one tool — catalog order, first definition wins a tool."""

    @property
    def agent_names(self) -> list[str]:
        """Names of every domain agent that WOULD be built, catalog order."""
        return [d.name for d in self.definitions if d.name in self.claims]

    @property
    def top_level_names(self) -> list[str]:
        """The tool grant a top-level agent composed from this plan would
        end up with: domain-agent names + every tool no domain claimed."""
        claimed = {name for names in self.claims.values() for name in names}
        residual = [n for n in self.registered_names if n not in claimed]
        return [*self.agent_names, *residual]


def plan_domain_agents(
    tool_registry: "ToolRegistry",
    definitions: tuple[DomainAgentDefinition, ...] = DOMAIN_AGENT_DEFINITIONS,
) -> DomainAgentPlan:
    """Pure claim computation: assigns each registered tool to at most one
    domain (first definition wins, catalog order). No registration, no
    `AgentSpec` construction — safe to call before a runtime/loop exists
    (see `DomainAgentPlan`'s docstring) or purely to preview what
    `register_domain_agents()` would do."""
    claims: dict[str, list[str]] = {}
    claimed: set[str] = set()
    registered = tool_registry.names()
    # Sub-agents share the parent's `AgentContext`, so `invocation` cannot tell them
    # apart; these tools stay with the top-level assistant by never being claimed.
    top_level_only = get_chat_extension().top_level_only_tool_prefixes()
    for definition in definitions:
        if definition.needs_tool is not None and definition.needs_tool not in registered:
            continue
        names: list[str] = []
        for name in registered:
            if name in claimed or name.startswith(top_level_only):
                continue
            tool = tool_registry.resolve_by_name(name)
            app_name = tool.app_name
            if name in definition.tool_names or (app_name and app_name in definition.app_names):
                names.append(name)
                claimed.add(name)
        if names:
            claims[definition.name] = names
    return DomainAgentPlan(definitions=definitions, registered_names=tuple(registered), claims=claims)


def _combine_instructions(static: str | None, from_factory: str | None) -> str | None:
    """Both `extra_instructions` and `instructions_factory` are additive,
    not mutually exclusive — a domain can have static rules AND a
    per-request block computed from `AgentContext`."""
    parts = [p for p in (static, from_factory) if p]
    return "\n\n".join(parts) if parts else None


def _model_spec(provider: str, model: str | None, model_name: str, context_window: int | None) -> ModelSpec:
    """`context_window` is configured for `model_name`; a domain on another
    model falls back to that model's table entry."""
    name = model or model_name
    return ModelSpec(provider=provider, model=name, context_window=context_window if name == model_name else None)


def register_domain_agents(
    plan: DomainAgentPlan,
    tool_registry: "ToolRegistry",
    runtime: "AgentRuntime",
    context: "AgentContext | None" = None,
    *,
    provider: str,
    model_name: str,
    context_window: int | None = None,
    lazy_tools: "Callable[[ToolRegistry, list[str]], tuple[list[str], str]] | None" = None,
    shared_tool_names: frozenset[str] = frozenset(),
    code_tool_names: frozenset[str] = frozenset(),
    entity_tool_names: frozenset[str] = frozenset(),
) -> list[str]:
    """Materializes `plan`: builds one ReAct child `AgentSpec` per claimed
    domain and registers each as an `AgentTool` on `tool_registry`. Returns
    the tool names the TOP-LEVEL agent should actually be granted —
    ordinarily identical to `plan.top_level_names`, except a domain whose
    name collides with an already-registered tool is skipped (logged), and
    its claimed tools fall back to the residual grant instead of being
    silently dropped.

    `lazy_tools`, when given, is called once per domain with `(tool_registry,
    [*claimed_names, *delegate_names])` and must return `(tool_names,
    tool_disclosure)` for that child's `AgentSpec` — `tool_names` unchanged
    and `tool_disclosure="eager"` for a no-op decision, or `tool_names`
    augmented with meta-tool names (`list_toolsets`/...) and
    `tool_disclosure="lazy"` if it decided to group this domain's tools
    into lazily-disclosed toolsets. Keeps this module ignorant of env
    flags/thresholds/app_name grouping — see `lazy_tools_wiring.py::
    make_lazy_tools_decider`, the only real implementation of this
    callback today. Defaults to a no-op (every child stays eager, exactly
    today's behavior) when `None`.

    `shared_tool_names`, when given, is granted to EVERY built domain in
    ADDITION to its own claimed tools — for meta-capabilities that no
    single domain "owns" but every domain should still be able to reach
    (today: the read-only skill tools `load_skill`/`skill_search`, passed
    by `factory.py` when the skills subsystem is on). These are NOT
    marked as claimed by anyone: the top level keeps them too (they were
    already in its residual grant before this call, since no
    `DomainAgentDefinition` lists them in `tool_names`/`app_names` — see
    `skills_wiring.py`'s "residual grant" comment), and a name not
    actually registered on `tool_registry` this request (skills
    disabled, or any other tool from a future caller) is silently
    skipped rather than granting a nonexistent tool. Without this, a
    domain agent's own `skill_preloading` PRE_AGENT pass (see that
    middleware's docstring) can only ever inject a skill's full body —
    never a "call load_skill if relevant" pointer, since the domain
    agent would have no `load_skill` to call.
    """
    claims = plan.claims
    registered = set(plan.registered_names)
    built: list[str] = []
    for definition in plan.definitions:
        claimed_names = claims.get(definition.name)
        if not claimed_names:
            continue
        delegate_names = [d for d in definition.delegate_agents if d in claims]
        # Sorted: a frozenset iterates in per-process hash order, and the tool
        # list is the start of every cached prompt prefix.
        shared = (
            shared_tool_names
            | (code_tool_names if definition.reads_code else frozenset())
            | (entity_tool_names if definition.reads_entities else frozenset())
        )
        shared_names = [n for n in sorted(shared) if n in registered]
        extra_instructions = _combine_instructions(
            definition.extra_instructions,
            definition.instructions_factory(
                context, [*claimed_names, *delegate_names, *shared_names]
            ) if definition.instructions_factory else None,
        )
        child_tool_names, tool_disclosure = (
            lazy_tools(tool_registry, [*claimed_names, *delegate_names, *shared_names])
            if lazy_tools is not None
            else ([*claimed_names, *delegate_names, *shared_names], "eager")
        )
        spec = AgentSpec(
            name=definition.name,
            description=definition.description,
            system_prompt=build_sub_agent_prompt(
                definition.domain, context,
                extra_instructions=extra_instructions,
                tool_names=child_tool_names,
            ),
            tool_names=child_tool_names,
            tool_disclosure=tool_disclosure,
            model=_model_spec(provider, definition.model, model_name, context_window),
            loop=ReActLoop(),
            max_turns=definition.max_turns,
        )
        try:
            tool_registry.register_tool(
                AgentTool(
                    spec, runtime, name=definition.name, description=definition.description,
                    share_parent_results=definition.share_parent_results,
                    result_note=definition.result_note,
                )
            )
        except (DuplicateToolNameError, DuplicateToolPathError):
            log_event(logger, "domain_agent.duplicate", level=logging.WARNING, role=definition.name)
            continue
        built.append(definition.name)
        log_event(
            logger, "domain_agent.built", level=logging.DEBUG, role=definition.name,
            tools=len(claimed_names), delegates=len(delegate_names),
        )

    # Only tools claimed by an agent that actually got built leave the
    # top level — a skipped registration must not orphan its tools. Uses
    # `plan.registered_names` (the pre-registration snapshot), not a fresh
    # `tool_registry.names()` read, so the newly-added AgentTool names
    # themselves can never leak into the residual list.
    all_claimed = {name for agent_name in built for name in claims[agent_name]}
    residual = [n for n in plan.registered_names if n not in all_claimed]
    return [*built, *residual]


def compose_domain_agents(
    tool_registry: "ToolRegistry",
    runtime: "AgentRuntime",
    context: "AgentContext | None" = None,
    *,
    provider: str,
    model_name: str,
    context_window: int | None = None,
    definitions: tuple[DomainAgentDefinition, ...] = DOMAIN_AGENT_DEFINITIONS,
    lazy_tools: "Callable[[ToolRegistry, list[str]], tuple[list[str], str]] | None" = None,
    shared_tool_names: frozenset[str] = frozenset(),
    code_tool_names: frozenset[str] = frozenset(),
    entity_tool_names: frozenset[str] = frozenset(),
) -> list[str]:
    """Convenience: plan + register in one call, for callers that don't
    need the plan/register split (e.g. tests, or a caller with no need to
    steer anything on the plan before registration happens)."""
    plan = plan_domain_agents(tool_registry, definitions)
    return register_domain_agents(
        plan, tool_registry, runtime, context,
        provider=provider, model_name=model_name, context_window=context_window, lazy_tools=lazy_tools,
        shared_tool_names=shared_tool_names, code_tool_names=code_tool_names,
        entity_tool_names=entity_tool_names,
    )


__all__ = [
    "DOMAIN_AGENT_DEFINITIONS",
    "DomainAgentDefinition",
    "DomainAgentPlan",
    "compose_domain_agents",
    "plan_domain_agents",
    "register_domain_agents",
]
