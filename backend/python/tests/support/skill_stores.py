"""The edition's skill store (`app.edition_services.skill_store`) as one caller holds it: scoped to the caller, reading
the whole org, or the builtin seeder's."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

from app.agents.agent_loop.skills.builtin_seeder import SEED_IDENTITY
from app.agents.agent_loop.skills.graph_store import GraphSkillStore, SkillVisibility
from app.edition_services import skill_store as edition_skill_store


def skill_store(
    graph: Any,  # noqa: ANN401 - a graph provider or a test's stand-in
    org_id: str, user_id: str, *, visibility_scope: str | None = None, **kwargs: Any,  # noqa: ANN401
) -> GraphSkillStore:
    """`visibility_scope` narrows reads to that person's skills and the builtins; None reads every skill of the org."""
    visibility = SkillVisibility.everyone() if visibility_scope is None else SkillVisibility.of([visibility_scope])
    return edition_skill_store(
        graph, org_id, user_id, visibility=visibility, allow_builtin_writes=user_id == SEED_IDENTITY, **kwargs,
    )


async def delete_keeping_history(store: GraphSkillStore, name: str, **kwargs: Any) -> bool:  # noqa: ANN401
    """A delete that leaves the skill's versions and stored files, as deletes did before they took them along (or
    one whose cleanup failed): the state the orphan sweep, erasure and the file migration still meet."""
    with patch("app.agents.agent_loop.skills.graph_store._erase_skill", new=AsyncMock(return_value=set())):
        return await store.delete_skill(name, **kwargs)
