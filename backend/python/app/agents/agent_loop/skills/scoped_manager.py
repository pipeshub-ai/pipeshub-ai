"""`ScopedSkillManager`: a per-agent read-scoping decorator over
`SkillManager` (Open/Closed — `agent_loop_lib` itself is untouched; this is
purely an adapter-layer wrapper, same spirit as `GraphSkillStore`'s
`SkillVisibility` but for a DIFFERENT axis: "which skills is THIS agent
allowed to see this turn" rather than "which skills did THIS user create").

Only wraps the read/activation surface the prompt builder and the 5 skill
tools actually walk through (`catalog_snapshot`/`list_skills`/`search`/
`get_skill`/`activate_skill`/`load_resource`) — everything else (create/
update/delete/versions/health/usage tracking) passes straight through via
`__getattr__` delegation, since assignment scoping is a "what can this
agent see/load" concern, not a governance one; an agent that can call
`skill_manage` at all already has the same write authority it always did.

Assignment semantics (see the plan's Phase 4): an agent with an EMPTY
`allowed_names` set has no explicit assignment and sees the full upstream
catalog unfiltered (today's behavior, unchanged) — wrapping only ever
narrows, so `PipesHubAgentFactory` only bothers constructing this wrapper
when `context.agent_skills` is non-empty (see `skills_wiring.build_skill_manager`).
An assignment narrows the person's own skills away, never the org's builtin
packs: the same offer (`skills.offer`) an engine run of the agent mounts.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Collection

    from app.agent_loop_lib.modules.providers.skills.base import (
        Skill,
        SkillFilter,
        SkillMatch,
        SkillMetadata,
        SkillSource,
        SkillStatus,
    )
    from app.agent_loop_lib.modules.providers.skills.manager import SkillManager

__all__ = ["ScopedSkillManager"]


class ScopedSkillManager:
    def __init__(
        self, manager: "SkillManager", allowed_names: set[str], *, held_back: "Collection[str]" = (),
    ) -> None:
        """`held_back`: the skills the run could see but for the trust check, which a load by name is told of
        even where admission already left them out of `allowed_names`."""
        self._manager = manager
        self._allowed = set(allowed_names)
        self._held_back = held_back

    def __getattr__(self, item: str) -> Any:  # noqa: ANN401 - transparent delegation
        return getattr(self._manager, item)

    def _shown(self, metadata: "SkillMetadata") -> bool:
        from app.agent_loop_lib.modules.providers.skills.base import SkillSource

        return metadata.name in self._allowed or metadata.source == SkillSource.BUILTIN

    def _visible(self, name: str) -> bool:
        return name in self._allowed or any(m.name == name and self._shown(m) for m in self._manager.catalog_snapshot())

    def _require_visible(self, name: str) -> None:
        from app.agent_loop_lib.core.exceptions import RegistryError

        if self._visible(name):
            return
        if name in self._held_back:
            from app.agents.agent_loop.skills.graph_store import held_back_text

            raise RegistryError(held_back_text(name))
        raise RegistryError(f"Skill {name!r} is not assigned to this agent")

    # ---- Tier 1: catalog -----------------------------------------------

    def catalog_snapshot(self) -> "list[SkillMetadata]":
        return [m for m in self._manager.catalog_snapshot() if self._shown(m)]

    async def list_skills(self, filter: "SkillFilter | None" = None) -> "list[SkillMetadata]":
        metadatas = await self._manager.list_skills(filter)
        return [m for m in metadatas if self._shown(m)]

    async def search(
        self,
        query: str = "",
        *,
        category: str | None = None,
        subcategory: str | None = None,
        tags: "list[str] | None" = None,
        status: "SkillStatus | None" = None,
        source: "SkillSource | None" = None,
        limit: int = 10,
    ) -> "list[SkillMatch]":
        # Every match, then filter: the index knows nothing of per-agent scoping, so any cut before the filter
        # can fill the limit with skills the agent may not see and hide one it may.
        matches = await self._manager.search(
            query, category=category, subcategory=subcategory, tags=tags,
            status=status, source=source, limit=max(len(self._manager.catalog_snapshot()), limit),
        )
        return [m for m in matches if self._shown(m.skill)][:limit]

    # ---- Tier 2/3: activation + resources --------------------------------

    async def get_skill(self, name: str) -> "Skill":
        self._require_visible(name)
        return await self._manager.get_skill(name)

    async def activate_skill(self, name: str, session_id: str | None = None) -> "Skill":
        self._require_visible(name)
        return await self._manager.activate_skill(name, session_id)

    async def create(self, *args: Any, **kwargs: Any) -> "SkillMetadata":  # noqa: ANN401
        """A skill this run made is the run's to use and edit for the rest of it, whatever it was assigned."""
        metadata = await self._manager.create(*args, **kwargs)
        self._allowed.add(metadata.name)
        return metadata

    async def load_resource(self, name: str, path: str) -> str | bytes:
        self._require_visible(name)
        return await self._manager.load_resource(name, path)
