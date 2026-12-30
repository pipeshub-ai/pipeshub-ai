"""Single composition root for `SkillManager` construction (Dependency
Inversion — both the agent runtime, via `skills_wiring.py`, and the REST
management API, via `api/routes/skills.py`, depend on this module's
factory functions and their `SkillManager` return type; neither builds
`GraphSkillStore`/`SemanticSkillIndex`/`GraphUsageTracker`/`SkillGovernor`
itself).

Two profiles, one assembly path (`_build_manager`):

- `build_runtime_skill_manager` — the agent-loop profile: the running
  user's own skills, the builtins, and the skills the agent being run
  assigns (`SkillVisibility`; an agent's `ScopedSkillManager` layer then
  narrows the catalog to that assignment — see `scoped_manager.py`),
  plus the learning-loop `LLMSkillExtractor`. Builtin packs are seeded at
  service startup (`reconcile_builtin_skills_for_orgs`); a request only
  schedules a background reconcile for an org that startup missed.
- `build_management_skill_manager` — the REST profile: creator-scoped
  reads (management endpoints only ever act on the caller's own skills;
  builtins stay visible), no extractor (`learn_from_execution` is a
  runtime-only concern the REST surface never calls), and no *automatic*
  builtin seeding baked into construction — `GET /api/v1/skills`
  (`list_skills`) is the one management route that opts back in by
  calling `sync_builtin_skills` itself, so a brand-new org sees builtin
  skills in the UI without needing its first chat turn first. Every other
  management route (create/update/delete/...) stays pure.

Both profiles share the exact same store/index/tracker/governor stack, so
governance, versioning, and audit behavior can never drift between "what
an agent sees this turn" and "what the management UI shows" beyond the
one deliberate difference (what is shared through an agent) above.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import os
from typing import TYPE_CHECKING, Any

from app.agent_loop_lib.core.exceptions import RegistryError
from app.agent_loop_lib.modules.providers.skills.base import SkillSource
from app.agent_loop_lib.modules.providers.skills.evaluator import RubricSkillEvaluator
from app.agent_loop_lib.modules.providers.skills.extractor import LLMSkillExtractor
from app.agent_loop_lib.modules.providers.skills.governor import (
    ManualReviewGovernor,
    SkillGovernor,
)
from app.agent_loop_lib.modules.providers.skills.loader import iter_skill_dirs
from app.agent_loop_lib.modules.providers.skills.manager import (
    SkillManager,
    SkillManagerConfig,
)
from app.agent_loop_lib.modules.providers.skills.validator import SkillValidator
from app.agents.agent_loop.skills.audit_governor import AuditGovernor
from app.agents.agent_loop.skills.builtin_seeder import (
    SEED_IDENTITY,
    BuiltinSkillSeeder,
    builtin_pack_roots,
)
from app.agents.agent_loop.skills.graph_store import (
    SkillVisibility,
    member_teams,
)
from app.agents.agent_loop.skills.graph_tracker import GraphUsageTracker
from app.agents.agent_loop.skills.offer import skill_viewers
from app.agents.agent_loop.skills.semantic_index import SemanticSkillIndex
from app.config.constants.arangodb import CollectionNames
from app.core.org_jobs import for_each_org
from app.services.featureflag.platform_settings import is_skills_enabled
from app.utils.env_flags import (
    PIPESHUB_SKILLS_AUTO_APPROVE,
    PIPESHUB_SKILLS_LEARNING_ENABLED,
    PIPESHUB_SKILLS_WRITE_APPROVAL,
    env_flag,
)
from app.utils.logging_fields import log_event, log_once
from app.utils.user_lookup import is_live_identity

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection

    from app.agent_loop_lib.modules.providers.skills.base import SkillProvenance
    from app.agent_loop_lib.transport.registry import TransportRegistry
    from app.agents.agent_loop.context import AgentContext
    from app.agents.agent_loop.skills.ledger_manager import SkillOrigins
    from app.config.configuration_service import ConfigurationService
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

__all__ = [
    "skills_manager_config",
    "build_governor",
    "get_builtin_seeder",
    "sync_builtin_skills",
    "reconcile_builtin_skills",
    "reconcile_builtin_skills_for_orgs",
    "schedule_builtin_skill_reconcile",
    "reset_builtin_reconcile_state",
    "build_runtime_skill_manager",
    "build_management_skill_manager",
    "agent_grant",
    "agent_grant_owners",
    "runtime_visibility",
    "run_user_key",
    "vetted_owner_aliases",
]

logger = logging.getLogger(__name__)

_BUILTIN_PACKS_ROOT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "skills", "builtin_packs",
)

_builtin_seeder: BuiltinSkillSeeder | None = None
_builtin_seeder_load_failed = False

# org_id -> pack-versions key this process last reconciled that org at.
_reconciled_orgs: dict[str, tuple[tuple[str, str], ...]] = {}
_reconcile_tasks: dict[str, asyncio.Task] = {}


def skills_manager_config() -> SkillManagerConfig:
    """Env-driven config, identical for both profiles — governance/limits
    are an org/deployment policy, not something that should vary between
    "the agent this turn" and "the management UI"."""
    # Learned skills always wait for review; the old switch is read only to say it is ignored.
    if env_flag(PIPESHUB_SKILLS_AUTO_APPROVE) and log_once("skills.auto_approve_ignored"):
        log_event(logger, "skills.auto_approve_ignored", level=logging.WARNING, flag=PIPESHUB_SKILLS_AUTO_APPROVE)
    return SkillManagerConfig(
        auto_approve=False,
        write_approval=env_flag(PIPESHUB_SKILLS_WRITE_APPROVAL),
        learning_enabled=env_flag(PIPESHUB_SKILLS_LEARNING_ENABLED),
        catalog_render_limit=int(os.getenv("PIPESHUB_SKILLS_CATALOG_RENDER_LIMIT", "40")),
    )


def build_governor(
    config: SkillManagerConfig,
    graph_provider: "IGraphDBProvider | None",
    org_id: str,
    user_id: str,
) -> SkillGovernor:
    """Every learned skill waits for an org admin's review (the product has no auto-approve), with
    `AuditGovernor` layered on top whenever a graph provider is available, regardless of which profile is asking."""
    base: SkillGovernor = ManualReviewGovernor()
    if graph_provider is None:
        return base
    return AuditGovernor(base, graph_provider, org_id, user_id)


def get_builtin_seeder() -> BuiltinSkillSeeder | None:
    """Parses + validates `builtin_packs/` at most once per process — every
    org's manager construction reuses the same in-memory packs. A load/
    validation failure is logged once and cached as a permanent no-op for
    the process rather than retried every request."""
    global _builtin_seeder, _builtin_seeder_load_failed
    if _builtin_seeder is None and not _builtin_seeder_load_failed:
        try:
            _builtin_seeder = BuiltinSkillSeeder(builtin_pack_roots(_BUILTIN_PACKS_ROOT))
        except Exception:
            _builtin_seeder_load_failed = True
            logger.exception("skills: failed to load builtin_packs/ — builtin skills disabled")
    return _builtin_seeder


def _versions_key(seeder: BuiltinSkillSeeder) -> tuple[tuple[str, str], ...]:
    return tuple(sorted(seeder.pack_versions.items()))


def _is_reconciled(org_id: str, seeder: BuiltinSkillSeeder) -> bool:
    return _reconciled_orgs.get(org_id) == _versions_key(seeder)


def reset_builtin_reconcile_state() -> None:
    """Test hook: forget which orgs this process has reconciled."""
    _reconciled_orgs.clear()
    _reconcile_tasks.clear()


async def _reconcile(graph_provider: "IGraphDBProvider", org_id: str) -> None:
    seeder = get_builtin_seeder()
    if seeder is None or _is_reconciled(org_id, seeder):
        return
    from app.edition_services import skill_store

    seed_store = skill_store(
        graph_provider, org_id, SEED_IDENTITY, visibility=SkillVisibility.everyone(), allow_builtin_writes=True,
    )
    try:
        settled = await seeder.sync(seed_store)
    except Exception:
        logger.exception("skills: builtin skill seeding failed for org %s", org_id)
        return
    if settled:
        _reconciled_orgs[org_id] = _versions_key(seeder)
    else:
        logger.warning("skills: builtin skill seeding incomplete for org %s; the next request retries", org_id)


def _reconcile_task(graph_provider: "IGraphDBProvider", org_id: str) -> asyncio.Task:
    """The org's one in-flight reconcile, started if none is running, so startup,
    agent requests and the skills listing never sync the same org twice at once."""
    task = _reconcile_tasks.get(org_id)
    if task is None:
        task = asyncio.get_running_loop().create_task(_reconcile(graph_provider, org_id))
        _reconcile_tasks[org_id] = task

        def _forget(done: asyncio.Task) -> None:
            if _reconcile_tasks.get(org_id) is done:
                del _reconcile_tasks[org_id]

        task.add_done_callback(_forget)
    return task


async def reconcile_builtin_skills(graph_provider: "IGraphDBProvider", org_id: str) -> None:
    """Seeds/upgrades this org's copies of the in-repo builtin packs, at most
    once per (org, pack versions) per process. Idempotent (the seeder upserts),
    so concurrent workers converge; never raises — a failure, or a pack the
    seeder could not write, is logged and retried on the next call."""
    seeder = get_builtin_seeder()
    if seeder is None or _is_reconciled(org_id, seeder):
        return
    # Shielded: a caller that is cancelled must not cancel the reconcile others share.
    await asyncio.shield(_reconcile_task(graph_provider, org_id))


async def reconcile_builtin_skills_for_orgs(
    graph_provider: "IGraphDBProvider", config_service: "ConfigurationService",
) -> None:
    """Service-startup reconcile for every active org with skills switched on
    (sequential: this is background work and should not compete with request
    traffic), each in its own org context, where its switch is read too. A
    deleted org is inactive and keeps no data, so it is not seeded. Never raises: a failure is logged, and requests retry per org."""
    async def reconcile(org_id: str) -> None:
        if await is_skills_enabled(config_service):
            await reconcile_builtin_skills(graph_provider, org_id)

    try:
        await for_each_org(graph_provider, "builtin_skills", reconcile, logger, active=True)
    except Exception as e:
        logger.warning("skills: builtin skill seeding did not run at startup (requests will retry): %s", type(e).__name__)


def schedule_builtin_skill_reconcile(graph_provider: "IGraphDBProvider", org_id: str) -> None:
    """Request-path hook for orgs the startup reconcile did not cover (created
    since, or startup failed): starts one background reconcile per org and
    returns immediately."""
    seeder = get_builtin_seeder()
    if seeder is None or _is_reconciled(org_id, seeder):
        return
    _reconcile_task(graph_provider, org_id)


async def sync_builtin_skills(
    graph_provider: "IGraphDBProvider", org_id: str, manager: SkillManager,
) -> None:
    """Awaited variant for `GET /api/v1/skills`, so a fresh org sees builtin
    skills in the UI immediately; refreshes `manager` after a sync. Free once
    the org is reconciled for the current pack versions."""
    seeder = get_builtin_seeder()
    if seeder is None or _is_reconciled(org_id, seeder):
        return
    current = {
        m.name: m.pack_version for m in manager.catalog_snapshot() if m.source == SkillSource.BUILTIN
    }
    if current == seeder.pack_versions:
        _reconciled_orgs[org_id] = _versions_key(seeder)
        return
    await reconcile_builtin_skills(graph_provider, org_id)
    if _is_reconciled(org_id, seeder):
        await manager.refresh()


@functools.cache
def _reserved_skill_names() -> frozenset[str]:
    """Names of the builtin packs: only the seeder may create a skill under one. Read from the pack
    directories, not the loaded packs, so a pack that fails to load or validate still keeps its name. With no pack
    directory at all the names are unknown, so creating a skill is refused (an error is not cached, so a later call
    reads the directory again)."""
    if not os.path.isdir(_BUILTIN_PACKS_ROOT):
        raise RegistryError("The built-in skill packs are unavailable, so no skill can be created yet")
    return frozenset(os.path.basename(path) for path, _category, _sub in iter_skill_dirs(_BUILTIN_PACKS_ROOT))


async def vetted_owner_aliases(
    graph_provider: "IGraphDBProvider", owner_id: str, aliases: "Collection[str | None]",
) -> tuple[str, ...]:
    """The caller's own ids a stored row may carry besides the owner key. An alias is the
    caller's account id; nothing guarantees it is not also somebody's graph user key, and
    then it would match that person's rows. It is kept only when no user has it as a key
    (any org, so a clash can never widen access); a lookup that fails drops it. The read
    asks to raise on a database error: the providers otherwise answer None, which would
    read as "no clash". One read per alias when the store is built; the result is the store's for its life."""
    vetted: list[str] = []
    for alias in dict.fromkeys(a for a in aliases if a and a != owner_id):
        try:
            clash = await graph_provider.get_document(alias, CollectionNames.USERS.value, raise_on_error=True)
        except Exception:
            continue
        if clash is None:
            vetted.append(alias)
    return tuple(vetted)


async def _build_manager(
    graph_provider: "IGraphDBProvider",
    org_id: str,
    user_id: str,
    config: SkillManagerConfig,
    *,
    retrieval_service: Any,
    extractor_transport: "TransportRegistry | None",
    visibility: SkillVisibility,
    provenance: Callable[[], Awaitable[SkillProvenance]] | None = None,
    origins: "SkillOrigins | None" = None,
    own_skills: bool = True,
    is_admin: bool = False,
    **store_options: object,
) -> SkillManager:
    from app.edition_services import skill_store

    store = skill_store(
        graph_provider, org_id, user_id, visibility=visibility, provenance=provenance,
        also_visible=visibility.shared, origins=origins, own_skills=own_skills,
        is_admin=is_admin, reserved_names=_reserved_skill_names,
        **store_options,
    )
    index = SemanticSkillIndex(retrieval_service)
    # Usage answers only for what the store lets the caller see.
    tracker = GraphUsageTracker(graph_provider, org_id, user_id, visible=store.can_see)
    extractor = None
    # No user, no learning: a run whose runner could not be identified cannot queue a candidate,
    # so the extractor is not called (no model call that ends in a refused write).
    if extractor_transport is not None and config.learning_enabled and user_id:
        from app.agent_loop_lib.transport.registry import LazyTransport

        extractor = LLMSkillExtractor(LazyTransport(extractor_transport, "langchain"))
    evaluator = RubricSkillEvaluator(index=index)

    manager = SkillManager(
        store=store, index=index, tracker=tracker, validator=SkillValidator(),
        extractor=extractor, evaluator=evaluator,
        governor=build_governor(config, graph_provider, org_id, user_id), config=config,
    )
    await manager.start()
    return manager


def runtime_visibility(context: "AgentContext") -> SkillVisibility:
    """The same on both loops: the durable worker fills `AgentContext` as the query service does."""
    return SkillVisibility.of(skill_viewers(context), shared=_assigned_skills(context))


async def _is_callers_user_here(context: "AgentContext", key: str) -> bool:
    """Whether `key` names the caller's own user record in the run's org: the record's org is this org and its
    account id is the caller's. A failed read answers no."""
    from app.config.constants.arangodb import CollectionNames
    from app.core.org_context import org_of

    if not context.org_id or not context.user_id:
        return False
    try:
        user = await context.graph_provider.get_document(key, CollectionNames.USERS.value)
    except Exception:
        return False
    return isinstance(user, dict) and org_of(user) == context.org_id and user.get("userId") == context.user_id


async def run_user_key(context: "AgentContext") -> str | None:
    """The asker's graph user key, the kind of id a skill's `createdBy` holds: the one the route read
    with the user's details, else read from the user record (and kept on the context). None when there
    is no such user, the user is in another org, or the read failed. `context.user_id` is the account id,
    never a stand-in for it."""
    from app.core.org_context import org_of

    # A key the route read (kept on the context, or in the user's details) is used only when it names the caller's
    # own user in this org: one account can have a user in several orgs, and the route's details may carry another.
    info = getattr(context, "user_info", None)
    read = [getattr(context, "user_key", "")]
    if isinstance(info, dict):
        read += [info.get("_key"), info.get("userKey")]
    for key in dict.fromkeys(k for k in read if isinstance(k, str) and k):
        if await _is_callers_user_here(context, key):
            context.user_key = key
            return key
    from app.edition_config import user_lookup_scope
    from app.utils.user_lookup import get_caller_user

    try:
        user = await get_caller_user(
            context.graph_provider, context.user_id, **user_lookup_scope(context.org_id or None),
        )
    except Exception as e:
        log_event(logger, "skills.user_key_failed", level=logging.WARNING, error_class=type(e).__name__)
        return None
    key = user.get("_key") if isinstance(user, dict) else None
    if not isinstance(key, str) or not key:
        return None
    if context.org_id and org_of(user) not in (None, context.org_id):
        return None
    context.user_key = key
    return key


async def agent_grant_owners(graph: "IGraphDBProvider", org_id: str | None, owner: object) -> tuple[str, ...]:
    """The ids of an agent's owner ``owner`` (graph key or account id), as which the skills the agent assigns are
    seen. No id (``()``) when the owner is missing, not of this org, removed or disabled, so nothing assigned loads.
    A read that fails raises: an unreadable owner is not a gone one."""
    from app.core.org_context import org_of

    if not owner or not isinstance(owner, str):
        return ()
    doc = await graph.get_document(owner, CollectionNames.USERS.value, raise_on_error=True)
    if not doc and org_id:
        # A durable run pins the owner's account id, not their graph key: read this org's user by it.
        doc = await graph.get_user_by_user_id(owner, raise_on_error=True, org_id=org_id)
        owner = doc.get("_key") if isinstance(doc, dict) else None
    if not owner:
        return ()
    # A grant ends with its owner: an owner who was removed or switched off sees nothing, and
    # a record with no org, or in another org, is not this org's owner.
    if not isinstance(doc, dict) or org_of(doc) != org_id or not is_live_identity(doc):
        return ()
    # The owner's account id, which a skill stored before owner keys may still carry.
    return (owner, *await vetted_owner_aliases(graph, owner, (doc.get("userId"),)))


def _assigned_skills(context: "AgentContext") -> tuple[str, ...]:
    """The skills the run's agent assigns: a durable run's `agent_skills` also hold the asker's own."""
    assigned = getattr(context, "agent_assigned_skills", None)
    if assigned is None:
        assigned = getattr(context, "agent_skills", None)
    return tuple(n for n in assigned or () if isinstance(n, str) and n)


async def _agent_grant_owners(context: "AgentContext") -> tuple[str, ...] | None:
    """`agent_grant_owners` for the run's agent owner (`context.agent_owner_key`); `None` without an assignment
    (`_assigned_skills`)."""
    if not _assigned_skills(context):
        return None
    return await agent_grant_owners(context.graph_provider, context.org_id, getattr(context, "agent_owner_key", None))


async def agent_grant(graph: "IGraphDBProvider", org_id: str, agent_key: str | None) -> dict[str, Any]:
    """The `GraphSkillStore` options under which what the agent ``agent_key`` assigns is seen only while its owner
    can still see it (`agent_grant_owners`, `agent_grant_teams`), as `build_runtime_skill_manager` passes them.
    No agent: none. A read that fails raises."""
    if not agent_key:
        return {}
    agent = await graph.get_document(agent_key, CollectionNames.AGENT_INSTANCES.value, raise_on_error=True)
    owners = await agent_grant_owners(graph, org_id, agent.get("createdBy") if isinstance(agent, dict) else None)
    teams = await member_teams(graph, org_id, owners[:1]) if owners else ()
    return {"agent_grant_owners": owners, "agent_grant_teams": teams}


async def build_runtime_skill_manager(
    context: "AgentContext", transport_registry: "TransportRegistry",
    *, provenance: "Callable[[], Awaitable[SkillProvenance]] | None" = None,
    origins: "SkillOrigins | None" = None, own_skills: bool = True,
    pinned: "Collection[str]" = (), held_back: "dict[str, str] | None" = None,
) -> SkillManager | None:
    """Full profile for the agent loop. `None` when this request has no
    graph provider wired — the store hard-depends on `IGraphDBProvider`,
    so skills are unavailable rather than silently degraded to some other
    backend. Callers must check for `None` and skip the rest of the
    skills wiring. `provenance`: the run every
    write is stamped with (a durable run's label and conversation,
    FOLLOWUPS1-1). `origins` is told where each skill the store reads came
    from, for the answer's label. `own_skills=False` leaves the person's own
    skills out of a run whose answer others read. An imported skill the trust
    check does not admit is not listed or loaded: `held_back` gets what a load
    of its name is told.
    `pinned`: the skills the run reads at their pinned content, which
    `PinnedSkills` checks instead."""
    from app.harness.supply_chain.skills import SkillTrust

    if context.graph_provider is None:
        if log_once("agent_wiring.skills_no_graph_provider"):
            log_event(logger, "skills.unavailable", level=logging.WARNING, reason="no_graph_provider")
        return None

    config = skills_manager_config()
    # One owner id for everything the runtime stamps (skill `createdBy`, the OWNER edge, candidates,
    # usage): the graph user key, as the REST routes stamp it. A skill already stored under the
    # account id stays the same person's through the vetted alias. No resolved key, no write
    # identity: the store gets an empty user id, which owns nothing and refuses every write.
    owner_key = await run_user_key(context)
    if not owner_key and config.learning_enabled:
        log_event(logger, "skills.learning_skipped", level=logging.INFO, reason="runner_unresolved")
    aliases = await vetted_owner_aliases(context.graph_provider, owner_key, (context.user_id,)) if owner_key else ()
    grant_owners = await _agent_grant_owners(context)
    if grant_owners is not None:
        from app.agents.agent_loop.skills_wiring import _saved_agent_key

        if _saved_agent_key(context) is None and not getattr(context, "agent_owner_key", None):
            # The assistant is no saved agent and has no owner: what its run pins is the person's own offer, so the
            # person grants it. A saved agent's owner who is gone or switched off grants nothing.
            grant_owners = (owner_key, *aliases) if owner_key else ()
    manager = await _build_manager(
        context.graph_provider, context.org_id, owner_key or "", config,
        retrieval_service=context.retrieval_service,
        extractor_transport=transport_registry,
        # Never the raw account id unvetted, and never the org-wide view: a skill reaches another
        # person's run only through the agent's assignment.
        visibility=SkillVisibility.of(
            [owner_key, *aliases], shared=_assigned_skills(context),
            teams=await member_teams(context.graph_provider, context.org_id, [owner_key]),
        ),
        provenance=provenance,
        origins=origins,
        own_skills=own_skills,
        account_id=aliases[0] if aliases else None,
        agent_grant_owners=grant_owners,
        # The owner's teams: a skill shared with one of them stays granted as the owner's own does.
        agent_grant_teams=await member_teams(context.graph_provider, context.org_id, grant_owners[:1]) if grant_owners else (),
        # A run's writes are the model's: it changes no shared skill (`GraphSkillStore._check_writable`).
        run_writes=True,
        trust=SkillTrust(getattr(context, "config_service", None)),
        pinned=pinned,
        held_back=held_back,
    )
    schedule_builtin_skill_reconcile(context.graph_provider, context.org_id)
    return manager


async def build_management_skill_manager(
    graph_provider: "IGraphDBProvider",
    org_id: str,
    user_id: str,
    retrieval_service: Any,
    *,
    visibility: SkillVisibility | None = None,
    is_admin: bool = False,
    **store_options: object,
) -> SkillManager:
    """Management profile for the REST API: the caller's own skills and those
    shared with them (see `SkillVisibility`), no learning-loop extractor, no
    builtin-pack seeding side effect. Never returns `None` — routes call
    this only once `graph_provider` is already known to exist (same
    `get_services()` guard every other agent route uses).

    `is_admin` is passed only by a route that has checked the caller's live
    organization role. It lets the manager change a builtin's availability;
    it gives no access to a member's skill.

    `store_options` are what the edition's store takes beyond these
    (`app.edition_services.skill_store`)."""
    config = skills_manager_config()
    return await _build_manager(
        graph_provider, org_id, user_id, config,
        retrieval_service=retrieval_service,
        extractor_transport=None,
        visibility=visibility or SkillVisibility.of([user_id]),
        is_admin=is_admin,
        **store_options,
    )
