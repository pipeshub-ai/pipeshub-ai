"""With every Labs knowledge-graph flag at its default, a request is offered
the knowledge-graph tools and searches the entity types it was offered before
the flags existed. A flag default that changes what every user's model sees is
a product decision of its own, never a side effect.

The lists are what the toolset served before the flags were added, captured
from that tree with the same request state (``ENTITY_SEARCH_TOOL`` unset, the
entity store wired), with named-entity extraction off and on. ``find_members``
was added since, for every user on purpose; so was ``find_records``, which the
record query's default puts in place of the three listings by entity, person
and value where the graph store serves it."""

from __future__ import annotations

from typing import Any

import pytest

from app.agent_loop_lib.tools.toolset import ToolsetBuilder
from app.agents.actions.knowledge_graph.knowledge_graph import KnowledgeGraph
from app.agents.agent_loop.knowledge_graph_policy import decide_knowledge_graph_policy
from app.services.featureflag.config.config import CONFIG
from app.services.featureflag.platform_settings import PLATFORM_SETTINGS_KEY

_ALWAYS = [
    "knowledgegraph__find_members", "knowledgegraph__find_records",
    "knowledgegraph__list_files", "knowledgegraph__lookup_record", "knowledgegraph__navigate", "knowledgegraph__search",
    "knowledgegraph__search_entities", "knowledgegraph__search_timeline",
]
_TYPES = ["category", "department", "language", "organization", "person", "record", "record_group", "subcategory", "topic"]
BEFORE_THE_FLAGS = {
    False: (_ALWAYS, _TYPES),
    True: (
        sorted([*_ALWAYS, "knowledgegraph__find_co_mentioned_entities"]),
        sorted([*_TYPES, "named_entity"]),
    ),
}


class _Settings:
    """Labs settings holding only the named-entity flag: every knowledge-graph flag at its default."""

    def __init__(self, named: bool) -> None:
        self.named = named

    async def get_config(self, key: str, default: Any = None, **_: Any) -> Any:  # noqa: ANN401
        if key == PLATFORM_SETTINGS_KEY:
            return {"featureFlags": {CONFIG.ENABLE_NAMED_ENTITY_EXTRACTION: self.named}}
        return default


class _Store:
    def serves(self, method: str) -> bool:
        return True


@pytest.mark.parametrize("named", [False, True])
async def test_the_default_flags_offer_the_tools_and_entity_types_offered_before_them(
    named: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ENTITY_SEARCH_TOOL", raising=False)
    monkeypatch.delenv("HIGH_ACCURACY_MODE", raising=False)
    monkeypatch.delenv("TIMELINE_SUMMARIES", raising=False)
    state: dict[str, Any] = {"config_service": _Settings(named), "entity_vector_store": object(), "graph_provider": _Store()}
    policy = await decide_knowledge_graph_policy(state)
    instance = KnowledgeGraph(state=state)
    declared = ToolsetBuilder(instance, name="knowledgegraph", description="", path_prefix="/tools/knowledgegraph").tools

    served = sorted(t.name for t in instance.tools_for_request(list(declared)))

    tools, types = BEFORE_THE_FLAGS[named]
    assert (served, sorted(policy.entity_types)) == (sorted(tools), types)
