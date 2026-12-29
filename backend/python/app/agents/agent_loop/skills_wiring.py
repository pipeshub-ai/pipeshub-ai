"""Phase 3 of the plan: wires agent_loop_lib's Skills subsystem (Phase 1's
library extensions + Phase 2's `app/agents/agent_loop/skills/` adapters)
into `PipesHubAgentFactory.create()`. Kept in its own module (rather than
inlined into `factory.py`) so the already-long factory stays readable and
this feature's env gate/wiring is one grep away.

Gated by two layers, both default ON, both must be true: `PIPESHUB_ENABLE_SKILLS`
(this module's `skills_enabled()`, a deployment-level env kill-switch — same
rollout convention as `PIPESHUB_USE_COMPOSED_AGENTS` elsewhere in this adapter
layer) and the `ENABLE_SKILLS` org-level platform feature flag (Labs UI; see
`app.services.featureflag.platform_settings.is_skills_enabled`, read live per
request via `context.config_service`). Each is a deployment- or org-level
opt-OUT, not an
opt-in, so it stays on unless explicitly disabled (e.g. for a deployment
whose graph DB hasn't provisioned the `agentSkills*` collections/indexes
yet — see `app/schema/arango/documents.py`, `node_schema_registry.py`).
`build_skill_manager()` below still requires a `graph_provider` on the
request regardless of this flag; the flag alone never turns the feature
on for a request that has none.

Four call sites in `factory.py`, in this order:

1. `skills_enabled()` — the gate itself.
2. `build_skill_manager()` — right after `tool_registry` is built, before
   `plan_domain_agents()` runs (see below for why ordering matters).
3. `register_skill_tools()` — same spot, so the 5 skill tools land in
   `plan_domain_agents()`'s registered-tool snapshot. Only the `"skills"`
   group (the four read-only tools) is pinned; `skill_manage` sits in its
   own `"skill_authoring"` group and is fetched on demand. They claim no
   `app_name`/`tool_name` any `DomainAgentDefinition` claims (see
   `domain_agents.py`), so they always fall into the RESIDUAL grant and
   stay on the top-level agent under composition — no `domain_agents.py`
   change needed for THAT; they are meta-capabilities, not a domain.
   The four read-only ones (`DOMAIN_SHARED_SKILL_TOOL_NAMES`, everything
   but the `skill_manage` write surface) are ADDITIONALLY passed as
   `register_domain_agents()`'s `shared_tool_names` so every domain child
   gets them too, not just the top level — otherwise a domain-scoped
   child's own `skill_preloading` pass (see that middleware's docstring)
   could only ever inject a skill's full body, never a "call load_skill
   if relevant" pointer, since it would have no `load_skill` to call.
4. `register_skill_preloading()` — added to `hooks` inside `_build_hooks`
   (PRE_AGENT, deterministic intent-match preload).
5. `register_skill_learning()` — added AFTER `AgentRuntime` is
   constructed (needs `runtime.run_child()` for the skill_writer
   sub-agent) — same `HookRegistry` instance already passed into that
   `AgentRuntime`, so appending to it post-construction is equivalent to
   having registered it earlier.
"""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING, Any

from app.agent_loop_lib.agent.loops import ReActLoop
from app.agent_loop_lib.agent.spec import AgentSpec, ModelSpec
from app.agent_loop_lib.hooks.events import HookEvent
from app.agent_loop_lib.hooks.middleware.builtin.skill_learning import (
    SkillLearning,
    SpawnSkillWriter,
)
from app.agent_loop_lib.hooks.middleware.builtin.skill_preloading import (
    skill_preloading,
)
from app.agent_loop_lib.modules.providers.skills.bundle import StagingSkillMaterializer
from app.agent_loop_lib.modules.providers.skills.manager import SkillManager
from app.agent_loop_lib.sandbox.coding.settings import (
    SandboxUnavailableError,
    resolve_sandbox_mode,
)
from app.agent_loop_lib.tools.builtin.data.skills import (
    LoadSkillResourceTool,
    LoadSkillTool,
    SkillManageTool,
    SkillSearchTool,
    SkillsListTool,
)
from app.agent_loop_lib.tools.errors import (
    DuplicateToolNameError,
    DuplicateToolPathError,
)
from app.agents.agent_loop.skills.manager_factory import build_runtime_skill_manager
from app.utils.env_flags import PIPESHUB_ENABLE_SKILLS, env_flag

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, MutableMapping

    from app.agent_loop_lib.hooks.registry import HookRegistry
    from app.agent_loop_lib.modules.providers.skills.base import SkillProvenance
    from app.agent_loop_lib.runtime.runtime import AgentRuntime
    from app.agent_loop_lib.tools.registry import ToolRegistry
    from app.agent_loop_lib.transport.registry import TransportRegistry
    from app.agents.agent_loop.context import AgentContext

__all__ = [
    "skills_enabled",
    "build_skill_manager",
    "catalog_size",
    "register_skill_tools",
    "register_skill_preloading",
    "register_skill_learning",
    "may_learn_from",
    "skill_writer",
    "DOMAIN_SHARED_SKILL_TOOL_NAMES",
]

logger = logging.getLogger(__name__)

# The default assistant's agent key: not a saved agent, so it has no configuration to name.
_ASSISTANT_PLACEHOLDER = "agentIdPlaceholder"
# Each answers with the names and descriptions of skills the run has not loaded.
_SKILL_LISTING_TOOLS = ("skills_list", "skill_search")
_SKILL_READ_TOOL_NAMES = (*_SKILL_LISTING_TOOLS, "load_skill", "load_skill_resource")
# Its own toolset, deliberately NOT in the essential/pinned set `factory.py`
# builds: `skill_manage` is the write surface and its schema is the single
# largest of the five (~670 of the ~1,210 tokens all five cost), yet a chat
# or search request never authors a skill. Grouping it separately keeps it
# behind `fetch_tools("skill_authoring")`/`search_tools`, so the turn-0
# prompt carries only the four read-only tools. The `skill_writer`
# sub-agent is unaffected — it resolves tools by registered NAME
# (`runtime.tool_registry.names()`), not by toolset membership.
_SKILL_WRITE_TOOL_NAMES = ("skill_manage",)

# Granted to EVERY domain agent (see `domain_agents.py::register_domain_agents`'s
# `shared_tool_names`), not just kept in the top level's residual grant —
# read-only discovery/fetch only, so a domain-scoped child (e.g.
# `coding_agent`) can act on its own `skill_preloading` pointer instead of
# that pointer being a dead end (see `skill_preloading.py`'s
# `_can_load_skills_on_demand`). `skill_manage` deliberately stays OUT:
# it is the write surface (create/edit/patch/delete a skill), which is a
# governance decision (`SkillManagerConfig.write_approval`), not something
# every scoped sub-agent should be able to trigger just by writing PDF
# code.
DOMAIN_SHARED_SKILL_TOOL_NAMES = frozenset(_SKILL_READ_TOOL_NAMES)
_SKILL_WRITER_MAX_TURNS = 8

# Adapted from `roles/builtin/skill_writer.py::SKILL_WRITER_ROLE` — cannot
# reuse it verbatim because that role's prompt ends with "call
# task_complete(...)" and PipesHubToolLoader never registers that tool;
# on this path a run ends the same way every other PipesHub agent turn
# does (a text-only, no-tool-call response — see `agent/loops.py::
# ReActLoop`), so the last rule is rewritten instead of pointing at a
# nonexistent tool.
_SKILL_WRITER_SYSTEM_PROMPT = (
    "You are a skill-distillation agent. You will be given a proposed skill — a name, "
    "a description, and an instructions body — already extracted from a real agent run "
    "that used it successfully. Your job is to refine and persist it, not invent one from "
    "scratch.\n\n"
    "- Pick (or keep) a concise, specific, lowercase kebab-case name (letters, digits, "
    "single hyphens only) — e.g. 'summarize-pdf-report', not 'helper' or 'skill-1'.\n"
    "- The description states WHEN to use this skill (what kind of request it matches), "
    "not what it does internally.\n"
    "- The body is step-by-step instructions that generalize the pattern — name the "
    "actual tools involved, but phrase it for any future goal of the same shape, not the "
    "one specific run it came from.\n"
    "- Before creating, check whether a similar skill already exists — call "
    "skill_search(query=<the proposed description>) once. If a near-duplicate exists, "
    "prefer skill_manage(action='edit', ...) or skill_manage(action='patch', ...) against "
    "it instead of creating a redundant new skill.\n"
    "- Do not invent tools that were not in the observed pattern. Be concise.\n\n"
    "Call skill_manage(action='create', name=..., description=..., body=..., category=..., "
    "subcategory=..., tags=...) exactly once (or an 'edit'/'patch' action against an "
    "existing near-duplicate) to persist the skill, then reply with a one-line summary of "
    "what you did — do not call any other tool afterward."
)


def skills_enabled() -> bool:
    """Deployment-level kill-switch for the whole subsystem (env var, default
    ON). This is the outer of two independent gates `factory.py` checks
    before wiring skills into a request — the inner, org-level gate is the
    ``ENABLE_SKILLS`` platform feature flag (see
    ``app.services.featureflag.platform_settings.is_skills_enabled``, also
    default ON, toggled per-org from Labs). Both must be true for skills to
    run: this env var lets an operator disable skills fleet-wide (e.g. a
    deployment whose graph DB hasn't provisioned the `agentSkills*`
    collections/indexes yet) independently of what any org has set in Labs.
    """
    return env_flag(PIPESHUB_ENABLE_SKILLS)


async def build_skill_manager(
    context: "AgentContext", transport_registry: "TransportRegistry",
    *, provenance: "Callable[[], Awaitable[SkillProvenance]] | None" = None, pinned: "Collection[str]" = (),
) -> SkillManager | None:
    """Composition (store/index/tracker/governor assembly, builtin-pack
    seeding) lives in `manager_factory.py`'s `build_runtime_skill_manager`,
    shared with the REST management API's `build_management_skill_manager`
    so the two profiles can never drift apart on anything but the one
    deliberate difference (creator visibility scope) documented there.

    When this request's agent has an explicit skill assignment
    (`context.agent_skills` — see `AgentContext`/`_parse_skills` in
    `api/routes/agent.py`), the returned manager is additionally wrapped in
    `ScopedSkillManager` (Phase 4 of the plan) so the prompt overview and
    all 5 skill tools only ever see/load that allowlist. An agent with NO
    explicit assignment (None) sees the running user's own skills and
    the builtins (`manager_factory.runtime_visibility`), never a co-worker's.

    The outermost layer is `LedgerSkillManager`: every skill the run is
    shown through it reaches the request's label with where it came from.
    A run whose answer others read (the edition's `reads_own_skills`)
    leaves out the person's own skills, which would make the answer theirs
    alone."""
    from app.agents.agent_loop.skills.ledger_manager import (
        LedgerSkillManager,
        SkillOrigins,
    )
    from app.modules.agents.chat_extension import get_chat_extension

    origins = SkillOrigins()
    held_back: dict[str, str] = {}
    built = await build_runtime_skill_manager(
        context, transport_registry, provenance=provenance, origins=origins,
        own_skills=get_chat_extension().reads_own_skills(context), pinned=pinned, held_back=held_back,
    )
    if built is None:
        return None
    from app.agents.agent_loop.skills.labelled_manager import ReadableFilesSkillManager

    # A file storage cannot hand out is a tool error the model reads, not a failed tool call.
    manager = ReadableFilesSkillManager(built)
    agent_skill_names = getattr(context, "agent_skills", None)
    if agent_skill_names is not None:
        from app.agents.agent_loop.skills.scoped_manager import ScopedSkillManager

        manager = ScopedSkillManager(manager, set(agent_skill_names), held_back=held_back)
    ledger = LedgerSkillManager(manager, origins, agent_key=_saved_agent_key(context), state=context.tool_state)
    if _listed_in(context.tool_state.get("previous_conversations")):
        await ledger.count_listed()
    return ledger


def _listed_in(turns: "list[dict[str, Any]] | None") -> bool:
    """Whether an earlier turn of the chat listed or searched the skills: the model is given that call's result again."""
    return any(
        isinstance(call, dict) and call.get("tool_name") in _SKILL_LISTING_TOOLS
        for turn in turns or () if isinstance(turn, dict) for call in turn.get("tool_results") or ()
    )


def _saved_agent_key(context: "AgentContext") -> str | None:
    """The run's saved agent, which the skills assigned to it belong to; None for the assistant."""
    key = getattr(context, "agent_key", None)
    tool_state = getattr(context, "tool_state", None) or {}
    if not key or key == _ASSISTANT_PLACEHOLDER or tool_state.get("is_placeholder_agent"):
        return None
    return key


def catalog_size(manager: Any) -> int:  # noqa: ANN401
    """How many skills the run's catalog advertises, for a log line: counted without telling the
    label ledger, since no model is given the count."""
    size = getattr(manager, "catalog_size", None)
    return size() if callable(size) else len(manager.catalog_snapshot())


def register_skill_tools(
    tool_registry: "ToolRegistry", manager: SkillManager, *, run_skill_files: MutableMapping[str, bytes] | None = None,
    code_execution: bool = True, writable: bool = True,
) -> None:
    """Registers the 5 skill tools under two groups — `"skills"` (read-only,
    pinned by `factory.py`) and `"skill_authoring"` (the `skill_manage` write
    surface, fetched on demand). Swallows a name/path collision (should never
    happen — none of PipesHub's own tools use these names) rather than failing
    request construction over an optional feature.

    ``writable=False`` leaves `skill_manage` and its group out (`AgentContext.can_write_skills`)."""
    try:
        tool_registry.register_tool(SkillsListTool(manager))
        # `run_skill_files`: the run's map of loaded skill files, which each `run_code` call stages into its sandbox.
        # `code_execution`: whether this conversation can run code, which the skill tools say when it can't.
        # On the host (`SANDBOX_MODE=local`) code runs with this service's own access, so only the caller's own
        # skills' files are staged there, never those of a skill shared with them.
        owns = manager.owns if code_execution and _code_runs_on_host() else None
        tool_registry.register_tool(LoadSkillTool(
            manager, materializer=StagingSkillMaterializer(run_skill_files, owns=owns), code_execution=code_execution,
        ))
        tool_registry.register_tool(LoadSkillResourceTool(manager, code_execution=code_execution, owns=owns))
        tool_registry.register_tool(SkillSearchTool(manager))
        if writable:
            tool_registry.register_tool(SkillManageTool(manager))
    except (DuplicateToolNameError, DuplicateToolPathError):
        logger.exception("skills_wiring: skill tool name/path collision — skills tools not registered")
        return
    tool_registry.register_toolset(
        "skills", "Search and load skills from the skill library.", list(_SKILL_READ_TOOL_NAMES),
    )
    if not writable:
        return
    tool_registry.register_toolset(
        "skill_authoring", "Create, edit, or delete a skill in the skill library.",
        list(_SKILL_WRITE_TOOL_NAMES),
    )


def _code_runs_on_host() -> bool:
    try:
        return resolve_sandbox_mode() == "local"
    except SandboxUnavailableError:
        return False


def register_skill_preloading(hooks: "HookRegistry", manager: SkillManager) -> None:
    """PRE_AGENT — deterministic intent-based preload, see
    `skill_preloading.py`'s module docstring for the tools-vs-middleware
    tradeoff this resolves."""
    hooks.on(HookEvent.PRE_AGENT).use(skill_preloading(
        manager,
        preload_body_threshold=float(os.getenv("PIPESHUB_SKILLS_PRELOAD_BODY_THRESHOLD", "0.75")),
        mention_threshold=float(os.getenv("PIPESHUB_SKILLS_PRELOAD_MENTION_THRESHOLD", "0.4")),
    ))


def may_learn_from(context: "AgentContext") -> "Callable[[], bool]":
    """Whether the run `context` serves may be distilled into a skill (`ChatExtension.may_learn_skills`), asked
    when it ends. `SkillLearning` records outcomes either way. Both loops' learning asks it."""
    from app.modules.agents.chat_extension import get_chat_extension

    return lambda: context.can_write_skills and get_chat_extension().may_learn_skills(context)


def register_skill_learning(
    hooks: "HookRegistry", manager: SkillManager, runtime: "AgentRuntime",
    *, provider: str, model_name: str, context_window: int | None = None, conversation_id: str | None = None,
    agent_key: str | None = None, context: "AgentContext | None" = None,
) -> None:
    """POST_AGENT — outcome tracking always runs; candidate extraction
    only actually does anything when `SkillManagerConfig.learning_enabled`
    (checked inside `SkillManager.learn_from_execution`), so this is safe
    to register unconditionally once `manager` exists — turning learning
    on/off is a config change, not a wiring one. Must be called AFTER
    `runtime` is constructed (`spawn_skill_writer` closes over it for
    `run_child()`), but the same `HookRegistry` instance `runtime.hooks`
    already holds, so appending here is equivalent to having registered
    it earlier."""

    learning: dict[str, Any] = {
        "manager": manager,
        "spawn_skill_writer": skill_writer(
            runtime, provider=provider, model_name=model_name, context_window=context_window,
        ),
        "source_session_id": conversation_id,
        "source_agent_key": agent_key,
    }
    if context is not None:
        learning["may_learn"] = may_learn_from(context)
    hooks.on(HookEvent.POST_AGENT).use(SkillLearning(**learning))


def skill_writer(
    runtime: "AgentRuntime", *, provider: str, model_name: str, context_window: int | None = None,
) -> SpawnSkillWriter:
    """The skill writer both loops' learning spawns once a run ends: a child agent on
    `runtime` with only the skill tools (today's loop: the POST_AGENT hook above; the
    durable harness: its post-run step, `app.harness.assembly.skill_learning`)."""

    async def _spawn_skill_writer(goal_description: str):
        from app.agent_loop_lib.core.types import Goal

        registered = runtime.tool_registry.names() if runtime.tool_registry is not None else []
        spec = AgentSpec(
            name="skill_writer",
            description="Distills a candidate skill from a finished run and persists it via skill_manage.",
            system_prompt=_SKILL_WRITER_SYSTEM_PROMPT,
            tool_names=[n for n in ("skill_search", "skill_manage") if n in registered],
            model=ModelSpec(provider=provider, model=model_name, context_window=context_window),
            loop=ReActLoop(),
            max_turns=_SKILL_WRITER_MAX_TURNS,
        )
        return await runtime.run_child(spec, Goal(description=goal_description), parent_run_ctx=None)

    return _spawn_skill_writer
