"""`PipesHubAgentFactory.create()` entity-tool grant: `search_entities` and
`find_records_by_entity` are granted from the first turn (a chat's tool list is
fixed at its first request, R4), and both are hidden when no entity vector
store is wired. With record query on, `find_records` takes the listing tools'
place and is granted from the first turn. The unlock hook itself is covered in
`test_progressive_entity_tools.py`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest

from app.agent_loop_lib.hooks.events import HookEvent
from app.agent_loop_lib.tools.decorators import tool
from app.agents.agent_loop.factory import PipesHubAgentFactory
from app.agents.agent_loop.hooks.progressive_tools import (
    PROGRESSIVE_FIND_RECORDS_TOOL_NAME,
    SEARCH_ENTITIES_TOOL_NAME,
)
from tests.unit.agents.adapter.conftest import FakeChatModel, make_context

if TYPE_CHECKING:
    from contextlib import AbstractContextManager


class _Settings:
    """A `ConfigurationService` whose Labs settings blob saves only ``saved``: every other flag reads its release default."""

    def __init__(self, saved: dict[str, bool] | None = None) -> None:
        self.saved = saved or {}

    async def get_config(self, key: str, default: Any = None, **_: Any) -> Any:  # noqa: ANN401
        return {"featureFlags": dict(self.saved)}


class _FakeKnowledgeGraphToolset:
    """Minimal stand-in for the real `KnowledgeGraph` action class."""

    def __init__(self, state: dict | None = None) -> None:
        self.state = state

    @tool(
        path="/tools/knowledgegraph/search",
        short_description="Search",
        description="Semantic search over indexed knowledge",
    )
    async def search(self, query: str) -> str:
        return "ok"

    @tool(
        path="/tools/knowledgegraph/search_entities",
        short_description="Search entities",
        description="Entity lookup",
    )
    async def search_entities(self, query: str) -> str:
        return "ok"

    @tool(
        path="/tools/knowledgegraph/find_records_by_entity",
        short_description="Find records by entity",
        description="Entity-to-record listing",
    )
    async def find_records_by_entity(self, entity_id: str) -> str:
        return "ok"

    @tool(
        path="/tools/knowledgegraph/find_records",
        short_description="Find records",
        description="Exact record query",
    )
    async def find_records(self, where: list | None = None) -> str:
        return "ok"


def _patch_knowledgegraph_toolset_registry() -> AbstractContextManager[Any]:
    fake_registry = MagicMock()
    fake_registry.get_all_toolsets.return_value = {
        "knowledgegraph": {
            "class": _FakeKnowledgeGraphToolset,
            "isInternal": True,
            "provider": "platform",
            "description": "Knowledge graph",
            "essential": True,
        },
    }
    return patch(
        "app.agents.registry.toolset_registry.get_toolset_registry",
        return_value=fake_registry,
    )


@pytest.fixture(autouse=True)
def _skills_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Same rationale as `test_factory_wiring.py`'s fixture of the same
    name: these tests assert grant/wiring shape only."""
    monkeypatch.setenv("PIPESHUB_ENABLE_SKILLS", "false")


async def _create(
    mode: str = "quick", *, with_store: bool = True, history: list | None = None, record_query: bool | None = False,
) -> tuple[Any, Any, Any]:
    context = make_context(
        llm=FakeChatModel(), has_knowledge=True, previous_conversations=history or [],
    )
    # The Labs settings, unreadable they would leave the knowledge-graph tools off (knowledge_graph_flags). The record
    # query is switched off unless a test asks for it: with it on, find_records takes the listing tools' place.
    # ``record_query=None`` leaves it at its release default.
    context.tool_state["config_service"] = _Settings({"KNOWLEDGE_GRAPH_RECORD_QUERY": False} if record_query is False else None)
    if with_store:
        context.tool_state["entity_vector_store"] = MagicMock()
    if record_query:
        from app.agents.agent_loop.knowledge_graph_policy import (
            KNOWLEDGE_GRAPH_POLICY_STATE_KEY,
            KnowledgeGraphMode,
            KnowledgeGraphPolicy,
        )

        context.tool_state[KNOWLEDGE_GRAPH_POLICY_STATE_KEY] = KnowledgeGraphPolicy(
            mode=KnowledgeGraphMode.FULL, record_query=True,
        )
    with _patch_knowledgegraph_toolset_registry():
        agent, runtime, _goal, _clarifying = await PipesHubAgentFactory().create(
            context, context.llm, mode, query="hello",
        )
    return context, agent, runtime


@pytest.mark.asyncio
class TestEntityToolGrant:
    async def test_search_entities_and_find_records_granted_from_the_start(self) -> None:
        """R4: the chat's tool list is fixed at its first request, so find_records_by_entity is in it with
        search_entities (its description says it takes an entityId from search_entities)."""
        _context, agent, runtime = await _create()

        assert SEARCH_ENTITIES_TOOL_NAME in agent.spec.tool_names
        assert runtime.tool_registry.has(PROGRESSIVE_FIND_RECORDS_TOOL_NAME)
        assert PROGRESSIVE_FIND_RECORDS_TOOL_NAME in agent.spec.tool_names
        assert "knowledgegraph__search" in agent.spec.tool_names

    async def test_entity_tools_hidden_without_entity_store(self) -> None:
        _context, agent, _runtime = await _create(with_store=False)

        assert SEARCH_ENTITIES_TOOL_NAME not in agent.spec.tool_names
        assert PROGRESSIVE_FIND_RECORDS_TOOL_NAME not in agent.spec.tool_names
        assert "knowledgegraph__search" in agent.spec.tool_names

    async def test_find_records_granted_when_history_used_entity_tools(self) -> None:
        history = [
            {"role": "user_query", "content": "what's tagged legal?"},
            {"role": "bot_response", "content": "…", "tool_results": [
                {"tool_name": SEARCH_ENTITIES_TOOL_NAME, "result": "{}"},
            ]},
        ]
        _context, agent, _runtime = await _create(history=history)

        assert PROGRESSIVE_FIND_RECORDS_TOOL_NAME in agent.spec.tool_names

    async def test_deep_mode_orchestrator_gets_no_entity_tools(self) -> None:
        _context, agent, _runtime = await _create("deep")

        assert SEARCH_ENTITIES_TOOL_NAME not in agent.spec.tool_names
        assert PROGRESSIVE_FIND_RECORDS_TOOL_NAME not in agent.spec.tool_names

    async def test_root_agent_spec_is_the_mutable_spec_the_hook_targets(self) -> None:
        context, agent, _runtime = await _create()

        assert context.root_agent_spec is agent.spec

    async def test_progressive_entity_tools_hook_registered_on_post_tool_use(self) -> None:
        _context, _agent, runtime = await _create()

        # A count alone passes when this hook is missing and an unrelated one
        # takes its place, so match the closure `progressive_entity_tools`
        # returns. Its behaviour is covered in test_progressive_entity_tools.py.
        qualnames = [
            getattr(mw, "__qualname__", "")
            for _matcher, mw in runtime.hooks.on(HookEvent.POST_TOOL_USE)._stack
        ]
        assert any(
            name.startswith("progressive_entity_tools.") for name in qualnames
        ), qualnames


@pytest.mark.asyncio
class TestExplorerEntityToolGrant:
    """Composed modes: the exploration child holds the entity tools under the
    same gating as the parent, and the parent keeps them."""

    async def test_explorer_gets_both_entity_tools_from_its_first_request(self) -> None:
        """R4, as for the parent: the child's tool list is fixed at its first request."""
        _context, agent, runtime = await _create("react")

        explorer = runtime.tool_registry.resolve_by_name("internal_exploration_agent")._spec
        assert SEARCH_ENTITIES_TOOL_NAME in explorer.tool_names
        assert PROGRESSIVE_FIND_RECORDS_TOOL_NAME in explorer.tool_names
        assert SEARCH_ENTITIES_TOOL_NAME in agent.spec.tool_names

    async def test_explorer_gets_no_entity_tools_without_an_entity_store(self) -> None:
        _context, _agent, runtime = await _create("react", with_store=False)

        explorer = runtime.tool_registry.resolve_by_name("internal_exploration_agent")._spec
        assert SEARCH_ENTITIES_TOOL_NAME not in explorer.tool_names
        assert SEARCH_ENTITIES_TOOL_NAME not in explorer.system_prompt

    async def test_the_explorers_own_entity_search_unlocks_find_records_for_it(self) -> None:
        from app.agent_loop_lib.tools.registry import ToolRegistry
        from app.agents.actions.knowledge_graph.ops.entity_filters import (
            ENTITY_INDEX_CACHE_KEY,
        )
        from app.agents.agent_loop.hooks.progressive_tools import (
            progressive_entity_tools,
        )
        from tests.unit.agents.adapter.test_progressive_entity_tools import (
            _SEARCH_ENTITIES_PATH,
            _noop_next,
            _result_ctx,
            _tool_scope,
        )

        context, _agent, runtime = await _create("react")
        explorer = runtime.tool_registry.resolve_by_name("internal_exploration_agent")._spec
        context.tool_state[ENTITY_INDEX_CACHE_KEY] = {"e1": {"type": "named_entity", "name": "Acme"}}
        ctx = _result_ctx(_tool_scope(explorer, ToolRegistry()), tool_path=_SEARCH_ENTITIES_PATH)

        await progressive_entity_tools(context)(ctx, _noop_next)

        assert PROGRESSIVE_FIND_RECORDS_TOOL_NAME in explorer.tool_names


@pytest.mark.asyncio
class TestRecordQueryToolGrant:
    async def test_by_default_find_records_is_in_the_first_grant(self) -> None:
        _context, agent, _runtime = await _create(record_query=None)

        assert "knowledgegraph__find_records" in agent.spec.tool_names
        assert PROGRESSIVE_FIND_RECORDS_TOOL_NAME not in agent.spec.tool_names

    async def test_without_the_flag_find_records_is_never_granted(self) -> None:
        history = [{"role": "bot_response", "content": "…", "tool_results": [
            {"tool_name": SEARCH_ENTITIES_TOOL_NAME, "result": "{}"}]}]
        _context, agent, _runtime = await _create(history=history)

        assert "knowledgegraph__find_records" not in agent.spec.tool_names

    async def test_with_the_flag_find_records_is_in_the_first_grant(self) -> None:
        """It replaces the people and value listings, which main offers from
        the first turn; withheld, a count or "assigned to" question had no
        listing tool until a search happened to run."""
        _context, agent, _runtime = await _create(record_query=True)

        assert "knowledgegraph__find_records" in agent.spec.tool_names
        assert PROGRESSIVE_FIND_RECORDS_TOOL_NAME not in agent.spec.tool_names
        assert SEARCH_ENTITIES_TOOL_NAME in agent.spec.tool_names

    async def test_with_the_flag_find_records_is_granted_without_an_entity_store(self) -> None:
        """It reads the graph alone, and the flag withdrew the listing tools it replaces."""
        _context, agent, _runtime = await _create(with_store=False, record_query=True)

        assert "knowledgegraph__find_records" in agent.spec.tool_names
        assert SEARCH_ENTITIES_TOOL_NAME not in agent.spec.tool_names
        assert PROGRESSIVE_FIND_RECORDS_TOOL_NAME not in agent.spec.tool_names

    async def test_with_the_flag_the_explorer_gets_find_records_from_the_start(self) -> None:
        _context, _agent, runtime = await _create("react", record_query=True)

        explorer = runtime.tool_registry.resolve_by_name("internal_exploration_agent")._spec
        assert "knowledgegraph__find_records" in explorer.tool_names
        assert PROGRESSIVE_FIND_RECORDS_TOOL_NAME not in explorer.tool_names

    async def test_with_the_flag_history_grants_find_records_only(self) -> None:
        history = [{"role": "bot_response", "content": "…", "tool_results": [
            {"tool_name": "knowledgegraph__find_records", "result": "Total: 3"}]}]
        _context, agent, _runtime = await _create(history=history, record_query=True)

        assert "knowledgegraph__find_records" in agent.spec.tool_names
        assert PROGRESSIVE_FIND_RECORDS_TOOL_NAME not in agent.spec.tool_names
