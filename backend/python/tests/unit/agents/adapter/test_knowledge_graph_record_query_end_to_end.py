"""KNOWLEDGE_GRAPH_RECORD_QUERY on, end to end through `PipesHubAgentFactory.create()` with the real `KnowledgeGraph`
toolset and the real loader: the Labs settings are read, the policy is decided, and the model is offered
`find_records` and none of the three listing tools it replaced, which stay callable by their old names for saved agents
and cached plans (`docs/record-query.md`, "One listing tool")."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agents.agent_loop.factory import PipesHubAgentFactory
from app.agents.agent_loop.knowledge_graph_policy import (
    ENTITY_SEARCH_TOOL_ENV_VAR,
    KNOWLEDGE_GRAPH_POLICY_STATE_KEY,
    KnowledgeGraphMode,
)
from app.services.featureflag.config.config import CONFIG
from tests.unit.agents.adapter.conftest import FakeChatModel, make_context
from tests.unit.agents.adapter.test_entity_search_tool_grant import (
    _MODES,
    _registry,
    _surface,
)
from tests.unit.agents.adapter.test_knowledge_graph_modes import _JIRA, _Settings

FIND_RECORDS = "knowledgegraph__find_records"
RETIRED = {
    "knowledgegraph__find_records_by_entity": "find_records_for_entity",
    "knowledgegraph__find_records_by_person": "find_records_for_person",
    "knowledgegraph__find_records_by_value": "find_records_for_value",
}


@pytest.fixture(autouse=True)
def _environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PIPESHUB_ENABLE_SKILLS", "false")
    monkeypatch.delenv(ENTITY_SEARCH_TOOL_ENV_VAR, raising=False)
    monkeypatch.delenv("HIGH_ACCURACY_MODE", raising=False)


async def _create(mode: str, *, record_query: bool = True) -> tuple[Any, Any, Any, Any]:
    settings = _Settings({CONFIG.KNOWLEDGE_GRAPH_RECORD_QUERY: record_query, CONFIG.ENABLE_NAMED_ENTITY_EXTRACTION: True})
    graph = MagicMock()
    graph.serves = MagicMock(return_value=True)
    context = make_context(
        llm=FakeChatModel(), has_knowledge=True, agent_knowledge=[_JIRA], config_service=settings,
        graph_provider=graph, query="How many tickets did Ravi close in March?",
    )
    context.tool_state["config_service"] = settings
    context.tool_state["graph_provider"] = graph
    context.tool_state["web_search_config"] = {"provider": "duckduckgo"}
    context.tool_state["entity_vector_store"] = MagicMock()
    with patch("app.agents.registry.toolset_registry.get_toolset_registry", return_value=_registry()), \
            patch("app.agents.agent_loop.tool_loader.ClientFactoryRegistry.get_factory", return_value=None):
        agent, runtime, goal, _clarifying = await PipesHubAgentFactory().create(
            context, context.llm, mode, query="How many tickets did Ravi close in March?",
        )
    return context, agent, runtime, goal


@pytest.mark.parametrize("mode", _MODES)
async def test_find_records_is_offered_and_the_three_retired_tools_are_callable_but_not_offered(mode: str) -> None:
    context, agent, runtime, goal = await _create(mode)
    policy = context.tool_state[KNOWLEDGE_GRAPH_POLICY_STATE_KEY]
    assert policy.record_query and policy.mode is KnowledgeGraphMode.FULL

    registry = runtime.tool_registry
    assert registry.has(FIND_RECORDS)
    _system, schemas = _surface(mode, agent, runtime, goal)
    offered = {s["name"] for s in json.loads(schemas) if isinstance(s, dict) and "name" in s} or {
        name for name in RETIRED if f'"{name}"' in schemas
    }
    assert FIND_RECORDS in schemas
    for name, route in RETIRED.items():
        assert not registry.has(name) and registry.is_hidden(name) and name not in registry.names()
        assert f'"name": "{name}"' not in schemas and name not in offered
        assert name not in agent.spec.tool_names

        merged = AsyncMock(return_value=(True, f"routed {route}"))
        with patch(f"app.agents.actions.knowledge_graph.ops.merged_listings.{route}", merged):
            output = await registry.resolve_by_name(name).execute()
        assert output.success and f"routed {route}" in str(output.content if hasattr(output, "content") else output)
        merged.assert_awaited_once()


async def test_with_record_query_off_the_three_listing_tools_are_offered_and_find_records_is_not() -> None:
    _context, agent, runtime, _goal = await _create("quick", record_query=False)
    registry = runtime.tool_registry
    assert not registry.has(FIND_RECORDS)
    assert registry.has("knowledgegraph__find_records_by_entity") and registry.has("knowledgegraph__find_records_by_person")
    assert not any(registry.is_hidden(name) for name in RETIRED)
