"""Wires agent_loop_lib's lazy-toolset progressive disclosure (`list_toolsets`/
`fetch_tools`/`search_tools` meta-tools + `tool_preloading` middleware) into
`PipesHubAgentFactory.create()`.

Grouping reuses the per-toolset `ToolsetGroup`s `PipesHubToolLoader.load()`
already registers for every connector it loads (`tool_loader.py`) — it does
NOT try to re-derive grouping from an `app_name` attribute on individual
`Tool` objects, because the connector tools loaded via `AgentLoopToolsetBuilder`
(`BoundMethodTool` instances) never had one; only the small number of
per-request dynamic tools (`PipesHubStructuredToolAdapter` — web_search,
execute_sql_query, ...) do. `group_connector_toolsets` below just re-parents
those EXISTING groups under one `"connectors"` category (see
`CONNECTORS_PARENT`), excluding whichever toolset names the caller has
already decided should stay essential (retrieval/knowledgehub/artifacts when
attached, skills — see `factory.py`'s `essential_toolset_names`).

Lazy disclosure itself is gated by `PIPESHUB_ENABLE_LAZY_TOOLS` (default ON —
this is the "search instead of ship every schema" progressive-disclosure
pattern, not an experimental feature) AND an automatic size threshold
(`PIPESHUB_LAZY_TOOLS_THRESHOLD`, default 20): a request with few enough
attached tools keeps the flat, eager path regardless, since there is no
token-budget problem to solve for it and eager disclosure is strictly
simpler to reason about. Below the threshold, or with the env kill-switch
off, this module's `make_lazy_tools_decider` always hands back its input
unchanged.

`PIPESHUB_LAZY_TOOLS_SCOPE` (`top_level` | `domain` | `both`, default
`top_level`) controls WHICH `AgentSpec`(s) actually flip to lazy disclosure:
- `top_level`: the top-level (react/quick/planExecute) agent's own grant —
  the highest-value case, since that's where an org with many attached
  connectors accumulates the most tool schemas.
- `domain`: each domain child (`register_domain_agents()`) goes lazy over
  its OWN claimed tools independently — relevant for a domain that claims
  many tools.
- `both`: both, independently (each side's threshold check runs against
  its own tool count).

Deliberately out of scope for this pass: `deep` mode's `OrchestratorLoop`.
Its top-level `spec.tool_names` is always just the 4 coordination tools
(never large — see `loops/orchestrator.py::COORDINATION_TOOL_NAMES`), and
its actual large pool (`domain_spec_factory`'s `default_tool_names`) is
already deterministically domain-scoped per `spawn_agent` call by the
orchestrating LLM itself (`spawn_agent`'s `tools` argument), which serves
the same "don't ship every schema to every sub-agent" goal through a
different, pre-existing mechanism. Revisit if that mechanism turns out to
be insufficient for orgs with very many connectors.
"""

from __future__ import annotations

import contextlib
import logging
import os
from typing import TYPE_CHECKING

from app.agent_loop_lib.hooks.events import HookEvent
from app.agent_loop_lib.hooks.middleware.builtin.tool_preloading import tool_preloading
from app.agent_loop_lib.tools.builtin.lazy_toolsets import (
    CallToolTool,
    FetchToolsTool,
    ListToolsetsTool,
    SearchToolsTool,
)
from app.agent_loop_lib.tools.errors import (
    DuplicateToolNameError,
    DuplicateToolPathError,
)
from app.agent_loop_lib.tools.index import ToolsetAwareToolIndex
from app.agents.agent_loop.connected_sources import MCP_PARENT as CONNECTED_MCP_PARENT
from app.utils.logging_fields import log_event
from app.utils.user_messages import where_to_authenticate

if TYPE_CHECKING:
    from collections.abc import Callable

    from app.agent_loop_lib.hooks.registry import HookRegistry
    from app.agent_loop_lib.tools.global_fallback import GlobalToolHit
    from app.agent_loop_lib.tools.registry import ToolRegistry
    from app.agents.agent_loop.context import AgentContext

__all__ = [
    "lazy_tools_enabled",
    "lazy_tools_threshold",
    "lazy_tools_scope",
    "should_apply_lazy_tools",
    "group_connector_toolsets",
    "PipesHubGlobalCatalogFallback",
    "register_lazy_tool_meta_tools",
    "register_tool_preloading",
    "make_lazy_tools_decider",
    "make_lazy_tools_planner",
    "listed_in_full",
    "META_TOOL_NAMES",
    "LAZY_ONLY_TOOL_NAMES",
    "HARNESS_TOOLSET",
    "HARNESS_TOOL_NAMES",
    "harness_granted",
    "CONNECTORS_PARENT",
    "MCP_PARENT",
]

logger = logging.getLogger(__name__)

# Public so callers (e.g. `factory.py`'s post-decision log line) can inspect
# which toolsets `group_connector_toolsets` nested under this category
# without duplicating the literal.
CONNECTORS_PARENT = "connectors"

# Parallel category for attached MCP servers (`agent_loop/mcp_tool_loader.py`'s
# `MCPToolProvider`). Unlike connector toolsets — which start out top-level
# (`parent=None`) and only get swept under `CONNECTORS_PARENT` later, by
# `group_connector_toolsets`, once lazy disclosure actually activates —
# `MCPToolProvider` registers each MCP instance's group with `parent=MCP_PARENT`
# from the moment it's loaded, unconditionally. This keeps MCP instance groups
# out of `group_connector_toolsets`'s candidate set (it only considers groups
# with `parent is None`), so an MCP server is never mistaken for a connector
# toolset and re-parented under `CONNECTORS_PARENT` instead.
#
# That exclusion used to ALSO suppress lazy activation outright: an agent
# with only MCP servers attached (no connector toolsets at all) produced an
# empty `candidates` list and `group_connector_toolsets` returned `False`,
# which `_decide` reads as "nothing to gain from going lazy" and pins to
# `"eager"` — binding every MCP tool's full schema on every turn no matter
# how many were attached. `group_connector_toolsets` now checks for MCP
# activity independently of `candidates` (see `has_nested_activity` there) so
# that case can still flip to lazy without re-parenting anything under
# `MCP_PARENT`.
MCP_PARENT = CONNECTED_MCP_PARENT

META_TOOL_NAMES: tuple[str, ...] = ("list_toolsets", "fetch_tools", "search_tools", "call_tool")
# Meta-tools only a lazy grant lists: under eager disclosure every tool the agent may call is already in its list.
LAZY_ONLY_TOOL_NAMES: tuple[str, ...] = ("list_toolsets", "fetch_tools", "call_tool")

# What the harness grants on every turn, whatever the person attached (ADR-OWD-07 D-DISC-1): every tool of the
# internal-tools toolset (the question card ask_user_question, ...), the meta
# tools, the artifact reader, the plan tool and final_answer. Left out of the threshold count on every call site, so
# a new harness tool never moves the person's own tools behind fetch_tools.
HARNESS_TOOLSET = "internaltools"
HARNESS_TOOL_NAMES: frozenset[str] = frozenset(
    {*META_TOOL_NAMES, "retrieve_artifact_content", "write_todos", "final_answer"}
)


def _service_agent(context: object) -> bool:
    """A service-account agent signs its actions in once, on the agent."""
    return bool(getattr(context, "is_service_account", False) or getattr(context, "service_agent", False))


def harness_granted(tool_registry: "ToolRegistry", tool_names: list[str]) -> frozenset[str]:
    """The names in ``tool_names`` the harness grants on every turn (``HARNESS_TOOLSET``'s and ``HARNESS_TOOL_NAMES``)."""
    internal = {
        name for group in tool_registry.toolsets() if group.name == HARNESS_TOOLSET for name in group.tool_names
    }
    return frozenset(name for name in tool_names if name in HARNESS_TOOL_NAMES or name in internal)


def lazy_tools_enabled() -> bool:
    """Kill-switch for the whole subsystem — defaults ON. Progressive tool
    disclosure only actually changes anything once `should_apply_lazy_tools`
    ALSO clears the size threshold below, so this default doesn't affect any
    agent with a modest number of attached toolsets."""
    return os.getenv("PIPESHUB_ENABLE_LAZY_TOOLS", "true").strip().lower() == "true"


def lazy_tools_threshold() -> int:
    raw = os.getenv("PIPESHUB_LAZY_TOOLS_THRESHOLD", "20")
    try:
        return int(raw)
    except ValueError:
        logger.warning("Invalid PIPESHUB_LAZY_TOOLS_THRESHOLD=%r, falling back to 20", raw)
        return 20


def lazy_tools_scope() -> str:
    value = os.getenv("PIPESHUB_LAZY_TOOLS_SCOPE", "top_level").strip().lower()
    if value not in ("top_level", "domain", "both"):
        logger.warning("Invalid PIPESHUB_LAZY_TOOLS_SCOPE=%r, falling back to 'top_level'", value)
        return "top_level"
    return value


def should_apply_lazy_tools(tool_count: int) -> bool:
    """The automatic-threshold half of activation — `tool_count` alone
    crossing the threshold is not sufficient; `lazy_tools_enabled()` (the
    env kill-switch) must also hold. Split out so `make_lazy_tools_decider`
    can short-circuit before doing any registry work."""
    return lazy_tools_enabled() and tool_count > lazy_tools_threshold()


def group_connector_toolsets(
    tool_registry: "ToolRegistry",
    tool_names: list[str],
    *,
    exclude: frozenset[str] = frozenset(),
) -> bool:
    """Re-parents every top-level `ToolsetGroup` already registered on
    `tool_registry` (by `PipesHubToolLoader.load()` for every connector it
    loads, or `register_skill_tools` for `"skills"`) under one
    `"connectors"` category group (see `ToolRegistry.register_toolset`'s
    `parent`) — EXCEPT groups named in `exclude` (the caller's essential
    set: retrieval/knowledgehub/artifacts when attached, skills — see
    `factory.py`'s `essential_toolset_names`) and `CONNECTORS_PARENT`
    itself (idempotency guard, see below).

    Only a group with at least one member in `tool_names` (the current
    grant) is considered — a group entirely outside this turn's grant
    (e.g. a domain child's own narrower claim) has nothing to hide behind
    `fetch_tools` for THIS spec. A group already nested under some other
    parent (i.e. this function already ran once against the same shared
    registry) is left alone rather than re-parented again.

    Idempotent in effect: re-registering the same name twice just replaces
    its group with the same membership (`ToolRegistry.register_toolset`
    always replaces by name), so calling this more than once per request
    (e.g. once for the top-level grant, once for a domain child's own
    claim, both against the SAME shared `tool_registry`) is safe and cheap.

    Returns whether there is anything worth hiding behind `fetch_tools` at
    all — which is NOT the same question as "did this function re-parent
    anything". An MCP instance group never needs re-parenting (it's
    registered under `MCP_PARENT` from the start — see that constant's
    docstring), so it's excluded from `candidates` above, but an MCP-only
    agent with zero connector toolsets would otherwise make this return
    `False` regardless of how many MCP tools/schemas it's carrying, pinning
    it to eager disclosure with no way to ever go lazy. `has_nested_activity`
    below answers the real question directly: does a group already nested under `MCP_PARENT` or
    `CONNECTORS_PARENT` have a member in THIS turn's grant, independent of
    `candidates`/re-parenting.
    """
    tool_name_set = set(tool_names)
    candidates = [
        group
        for group in tool_registry.toolsets()
        if group.parent is None
        and group.name not in (CONNECTORS_PARENT, MCP_PARENT)
        and group.name not in exclude
        # An on-demand group keeps its own line in the overview (ADR-SCH-03 D8).
        and not group.on_demand
        and any(name in tool_name_set for name in group.tool_names)
    ]
    # A group an earlier call already nested (a domain child's decision before the top level's, or the
    # durable loop deciding again) still hides tools of this grant: the answer depends on the grant, never
    # on which call grouped first (P4.10 FB-7).
    has_nested_activity = any(
        group.parent in (MCP_PARENT, CONNECTORS_PARENT) and any(name in tool_name_set for name in group.tool_names)
        for group in tool_registry.toolsets()
    )

    if not candidates:
        return has_nested_activity

    tool_registry.register_toolset(
        CONNECTORS_PARENT,
        "Connected app integrations (Jira, Slack, Confluence, Google Drive, ...). "
        "Call list_toolsets(toolset) with one of these names for a one-line "
        "description of every tool inside it, or fetch_tools(toolset) to load "
        "the real schemas directly.",
        [],
    )
    for group in candidates:
        tool_registry.register_toolset(
            group.name, group.description, group.tool_names, parent=CONNECTORS_PARENT,
        )
    log_event(
        logger, "toolsets.grouped", level=logging.DEBUG, toolsets=len(candidates),
        grouped_tools=sum(len(g.tool_names) for g in candidates), tools=len(tool_names),
    )
    return True


class PipesHubGlobalCatalogFallback:
    """Adapts PipesHub's process-wide toolset catalog (`ToolsetRegistry` —
    every toolset the app knows how to build, across every org, whether or
    not it's attached to THIS agent) as agent_loop_lib's
    `GlobalCatalogFallback`. `SearchToolsTool` only consults this when the
    CURRENT agent's own (per-request, attachment-filtered) registry has
    zero hits, so a hit here always means "exists somewhere, not usable by
    this agent right now" — never a duplicate of an already-visible tool.

    Auth-aware: a hit whose toolset is in `context.toolset_load_failures`
    with reason `"not_authenticated"` (configured on this agent, but
    `ToolInstanceCreator` failed OAuth/API-key auth when `PipesHubToolLoader`
    tried to load it — see `tool_loader.py`) is reported with that same
    reason instead of the generic `"not_attached"` default, so the model
    (and, via `EventType.TOOL_UNAVAILABLE`, the user) gets "this exists and
    is configured, you just need to authenticate it" instead of a flat
    "this doesn't exist" when a query names an unauthenticated toolset.

    MCP-aware the same way: a query matching a tool belonging to an attached
    MCP instance in `context.mcp_tool_load_failures` (runtime discovery
    failed this request — see `mcp_tool_loader.py`) is reported with reason
    `"mcp_unavailable"` instead of falling through to the connector-toolset
    scan below (an MCP instance is never in `ToolsetRegistry`, so it would
    otherwise just miss silently).

    Simple keyword/substring match over each toolset's discovered tool
    name + description — good enough for a rare fallback path; the primary
    ranked search stays in `ToolIndex`/`KeywordToolIndex`.
    """

    def __init__(self, context: "AgentContext | None" = None) -> None:
        self._context = context

    async def search(self, query: str, limit: int) -> list["GlobalToolHit"]:
        from app.agent_loop_lib.tools.global_fallback import GlobalToolHit
        from app.agents.agent_loop.tool_loader import (
            _has_tool_decorated_methods,
            _infer_path_prefix,
        )
        from app.agents.registry.toolset_registry import get_toolset_registry
        from app.connectors.core.registry.tool_builder import ToolProvider

        query_terms = [t for t in query.lower().split() if t]
        failures = self._context.toolset_load_failures if self._context is not None else {}

        hits: list[GlobalToolHit] = self._mcp_hits(query_terms, limit)
        if len(hits) >= limit:
            return hits[:limit]

        for ts_name, ts_meta in get_toolset_registry().get_all_toolsets().items():
            if ts_meta.get("provider") != ToolProvider.CONNECTOR.value:
                # Only a connector's toolset is something a user attaches or authenticates.
                continue

            ts_class = ts_meta.get("class")
            group_name = (
                _infer_path_prefix(ts_class, fallback_name=ts_name).rsplit("/", 1)[-1]
                if ts_class is not None and _has_tool_decorated_methods(ts_class)
                else ts_name
            )
            failure = failures.get(ts_name)
            reason = failure if failure in ("not_authenticated", "misconfigured") else "not_attached"

            for tool in ts_meta.get("tools", []):
                tool_name = tool.get("name", "")
                if not tool_name:
                    continue
                description = tool.get("description") or f"{group_name} {tool_name}"
                haystack = f"{tool_name} {description}".lower()
                if query_terms and not any(term in haystack for term in query_terms):
                    continue
                hits.append(GlobalToolHit(
                    # `__`, not `_` — matches the `{app}__{tool}` convention
                    # every OTHER globally-addressable tool name uses in this
                    # adapter layer (`BoundMethodTool.name`,
                    # `PipesHubStructuredToolAdapter.name`). A `hit.name` that
                    # doesn't match the name the tool would actually register
                    # under once attached is useless to a caller trying to
                    # reference it (e.g. an attach-flow follow-up call).
                    name=f"{group_name}__{tool_name}",
                    toolset=group_name,
                    description=self._describe(description, reason, ts_name),
                    reason=reason,
                ))
                if len(hits) >= limit:
                    return hits
        return hits

    def _describe(self, description: str, reason: str, ts_name: str) -> str:
        if reason == "not_authenticated":
            return (
                f"{description} — configured but not authenticated; "
                "tell the user to authenticate this toolset under "
                f"{where_to_authenticate(is_service_account=_service_agent(self._context))}."
            )
        if reason == "misconfigured":
            fix = (getattr(self._context, "toolset_misconfigurations", None) or {}).get(ts_name)
            return (
                f"{description} — configured, but its saved settings are wrong; "
                "signing in again won't help; tell the user whoever set the toolset up "
                "(its owner for a personal one, an administrator for a shared one) must fix them"
                + (f": {fix}" if fix else ".")
            )
        return description

    def _mcp_hits(self, query_terms: list[str], limit: int) -> list["GlobalToolHit"]:
        """Matches `query_terms` against the attached (but unavailable) tool
        list of every MCP instance in `context.mcp_tool_load_failures`.

        Reads `context.mcp_servers`' own `tools` list (the attachment's
        name/description, same source `mcp_tool_loader.py` used to build the
        removed schema-less fallback tool from) rather than live discovery —
        by definition, discovery already failed for these instances this
        request, so there is nothing live left to read.
        """
        from app.agent_loop_lib.tools.global_fallback import GlobalToolHit
        from app.agents.agent_loop.mcp_tool_loader import MCP_NAMES_STATE_KEY
        from app.agents.mcp.naming import build_namespaced_tool_name, namespace_key

        if self._context is None:
            return []
        failed_ids = {f.get("instanceId") for f in self._context.mcp_tool_load_failures if f.get("instanceId")}
        if not failed_ids:
            return []

        hits: list[GlobalToolHit] = []
        for server in self._context.mcp_servers:
            instance_id = server.get("instanceId")
            if instance_id not in failed_ids:
                continue
            server_name = server.get("name") or instance_id
            display_name = server.get("displayName") or server_name
            # The names `MCPToolProvider` assigned this request, so a hit names the group
            # and tool the server registers under once it is reachable again.
            instance = (self._context.mcp_server_configs.get(instance_id) or {}).get("instance") or {}
            names = self._context.tool_state.get(MCP_NAMES_STATE_KEY, {}).get(instance_id) or {
                "namespace": namespace_key(instance.get("typeId") or server.get("typeId"), server_name),
                "group": f"mcp_{namespace_key(None, server_name)}",
            }
            group_name = names["group"]

            for tool in server.get("tools") or []:
                tool_name = tool.get("name") or ""
                if not tool_name:
                    continue
                description = tool.get("description") or f"{display_name} {tool_name}"
                haystack = f"{tool_name} {description}".lower()
                if query_terms and not any(term in haystack for term in query_terms):
                    continue
                hits.append(GlobalToolHit(
                    name=build_namespaced_tool_name(names["namespace"], tool_name),
                    toolset=group_name,
                    description=(
                        f"{description} — {display_name} is attached but "
                        "unreachable right now (connection/timeout, not a "
                        "missing capability); tell the user it's temporarily "
                        "unavailable and to try again shortly."
                    ),
                    reason="mcp_unavailable",
                ))
                if len(hits) >= limit:
                    return hits
        return hits


def register_lazy_tool_meta_tools(
    tool_registry: "ToolRegistry", context: "AgentContext | None" = None,
) -> None:
    """Registers `list_toolsets`/`fetch_tools`/`search_tools`/`call_tool` if not
    already present on `tool_registry` — a no-op for a name that's already
    registered (e.g. a second call within the same request, once for the
    top-level grant and once for a domain child sharing the same registry).

    Called unconditionally by `factory.py` regardless of `tool_disclosure`
    — `fetch_tools`'/`list_toolsets`' visibility side effects are no-ops
    under eager disclosure (nothing is hidden to reveal), but `search_tools`
    still provides global discovery + auth-aware flagging (via
    `PipesHubGlobalCatalogFallback(context)`) either way: a zero-hit query
    against THIS agent's tools tells the model (and, via SSE, the user)
    when a matching tool exists but isn't attached/authenticated — see
    `SearchToolsTool`'s docstring and `EventType.TOOL_UNAVAILABLE`.
    """
    from app.agents.agent_loop.hooks.progressive_tools import (
        PROGRESSIVE_FIND_RECORDS_TOOL_NAME,
        SEARCH_ENTITIES_TOOL_NAME,
    )

    # hooks/progressive_tools.py grants it only when the search remembered an
    # entity; a failed or empty search leaves it withheld.
    tool_registry.defer_tool(
        PROGRESSIVE_FIND_RECORDS_TOOL_NAME,
        unlocked_by=SEARCH_ENTITIES_TOOL_NAME,
        condition="returns at least one entity",
    )
    already = (DuplicateToolNameError, DuplicateToolPathError)
    for tool_cls in (ListToolsetsTool, FetchToolsTool):
        with contextlib.suppress(*already):
            tool_registry.register_tool(tool_cls(tool_registry))
    with contextlib.suppress(*already):
        tool_registry.register_tool(CallToolTool())
    with contextlib.suppress(*already):
        # The model names the app as often as the action ("search ClickUp tasks"); preloading keeps
        # the plain index its thresholds are tuned to.
        tool_registry.register_tool(SearchToolsTool(
            tool_registry, index=ToolsetAwareToolIndex(), global_fallback=PipesHubGlobalCatalogFallback(context),
        ))


def register_tool_preloading(hooks: "HookRegistry") -> None:
    """PRE_AGENT — deterministic intent-based toolset preload, mirroring
    `skills_wiring.py::register_skill_preloading`. See `tool_preloading.py`'s
    module docstring for the tools-vs-middleware tradeoff this resolves.
    Safe to call even when no agent in this run ends up with
    `tool_disclosure="lazy"` — the middleware itself no-ops whenever the
    registry has no toolsets or the calling spec's grant is eager."""
    hooks.on(HookEvent.PRE_AGENT).use(tool_preloading(
        preload_threshold=float(os.getenv("PIPESHUB_LAZY_TOOLS_PRELOAD_THRESHOLD", "0.75")),
        mention_threshold=float(os.getenv("PIPESHUB_LAZY_TOOLS_MENTION_THRESHOLD", "0.4")),
    ))


def make_lazy_tools_planner(
    *,
    apply: bool,
    essential_names: frozenset[str] = frozenset(),
    context: "AgentContext | None" = None,
    uncounted_names: frozenset[str] = frozenset(),
    mode: str | None = None,
) -> "Callable[[ToolRegistry, list[str]], tuple[list[str], str]]":
    """Builds the `(tool_names, tool_disclosure)` decision function used at
    BOTH the top-level `AgentSpec` construction site (`factory.py`, called
    directly) and per domain child (`domain_agents.py::register_domain_agents`'s
    `lazy_tools` callback) — one implementation, two call sites, so
    `top_level`/`domain`/`both` scope (see this module's docstring) is just
    "which call site(s) pass `apply=True`", never a difference in the
    grouping/threshold logic itself.

    `essential_names` — toolset group names to exclude from grouping (see
    `group_connector_toolsets`'s `exclude` param) — is the caller's
    "essential" set, e.g. `factory.py`'s `essential_toolset_names`
    (retrieval/knowledgehub/artifacts when attached, plus `"skills"`).
    `context` is threaded into `PipesHubGlobalCatalogFallback` for
    auth-aware `search_tools` reasons. `uncounted_names` are left out of the
    threshold count (still granted): a tool a deployment switch adds must not
    by itself move a request from eager to lazy disclosure. Whatever the caller passes, the tools the harness grants
    on every turn (`harness_granted`) are never counted either.

    `apply=False` (this scope wasn't selected, or the env flag is off)
    always returns `(tool_names, "eager")` unchanged — zero behavior
    change.

    `mode` is the agent's tool-disclosure choice (C5.01, the pin's
    `toolDisclosure.mode`): `eager` lists every tool, `lazy` (and
    `filesystem`, which the loop has no files for) goes lazy whatever the
    count; `None` keeps the threshold.

    On-demand toolsets (`ToolsetGroup.on_demand`, ADR-SCH-03 D8) are never
    counted, and a grant holding one goes lazy whatever its size: when the
    grant would otherwise be eager, every other top-level group it holds is
    returned as the third element (groups to pin, so they stay listed in full)
    and only the on-demand groups wait behind discovery. `apply=False` and
    `mode="eager"` (an operator's or the agent's choice to list everything)
    still list everything.
    """

    def _plan(tool_registry: "ToolRegistry", tool_names: list[str]) -> tuple[list[str], str, list[str]]:
        on_demand = tool_registry.on_demand_tool_names() & set(tool_names)
        uncounted = uncounted_names | harness_granted(tool_registry, tool_names) | on_demand
        counted = sum(1 for name in tool_names if name not in uncounted)
        if not apply or mode == "eager":
            return tool_names, "eager", []
        past = mode in ("lazy", "filesystem") or should_apply_lazy_tools(counted)
        if past and group_connector_toolsets(tool_registry, tool_names, exclude=essential_names):
            return _with_meta_tools(tool_registry, tool_names, context), "lazy", []
        if on_demand:
            pins = listed_in_full(tool_registry, tool_names)
            return _with_meta_tools(tool_registry, tool_names, context), "lazy", pins
        return tool_names, "eager", []

    return _plan


def make_lazy_tools_decider(
    *,
    apply: bool,
    essential_names: frozenset[str] = frozenset(),
    context: "AgentContext | None" = None,
    uncounted_names: frozenset[str] = frozenset(),
    mode: str | None = None,
) -> "Callable[[ToolRegistry, list[str]], tuple[list[str], str]]":
    """`make_lazy_tools_planner` without the pins, for a call site whose grant holds no on-demand toolset (a domain
    child's claim) or that pins its own."""
    plan = make_lazy_tools_planner(
        apply=apply, essential_names=essential_names, context=context, uncounted_names=uncounted_names, mode=mode,
    )

    def _decide(tool_registry: "ToolRegistry", tool_names: list[str]) -> tuple[list[str], str]:
        names, disclosure, _pins = plan(tool_registry, tool_names)
        return names, disclosure

    return _decide


def _with_meta_tools(tool_registry: "ToolRegistry", tool_names: list[str], context: "AgentContext | None") -> list[str]:
    register_lazy_tool_meta_tools(tool_registry, context)
    return [*tool_names, *(m for m in META_TOOL_NAMES if m not in tool_names)]


def listed_in_full(tool_registry: "ToolRegistry", tool_names: list[str]) -> list[str]:
    """The top-level groups holding a tool of ``tool_names`` (a category by its descendants), on-demand ones aside:
    what stays listed in full when only on-demand toolsets go behind discovery."""
    names = set(tool_names)
    return [
        g.name
        for g in tool_registry.toolsets()
        if g.parent is None and not g.on_demand and any(n in names for n in tool_registry.tools_in_toolset(g.name))
    ]
