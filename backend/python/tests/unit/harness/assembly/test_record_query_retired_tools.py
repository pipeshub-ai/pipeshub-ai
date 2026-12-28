"""With record query on, a durable run is offered ``find_records`` and none of the three listing tools it replaced,
yet a saved agent or cached plan that still calls one by name is answered, as on the classic loop
(``docs/record-query.md``, "One listing tool"). The toolset source, catalog and tool port are the production ones;
only the toolset registry and the settings read are stood in for."""

from __future__ import annotations

import types
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

from app.agents.actions.knowledge_graph.knowledge_graph import KnowledgeGraph
from app.agents.agent_loop.context import AgentContext
from app.agents.agent_loop.knowledge_graph_policy import (
    ENTITY_SEARCH_TOOL_ENV_VAR,
    KNOWLEDGE_GRAPH_POLICY_STATE_KEY,
)
from app.harness.assembly.assembler import build_catalog
from app.harness.assembly.tool_sources import ToolsetSource
from app.services.featureflag.platform_settings import KnowledgeGraphFlags
from harness_core.kernel.core.messages import ToolCall
from harness_core.kernel.durable import ToolContext
from harness_core.provenance.rules import RECORDS_RULE
from harness_core.tools.durable_port import RegistryToolPort
from harness_core.tools.registry import ToolRegistry

if TYPE_CHECKING:
    import pytest

FIND_RECORDS = "knowledgegraph__find_records"
RETIRED = (
    "knowledgegraph__find_records_by_entity",
    "knowledgegraph__find_records_by_person",
    "knowledgegraph__find_records_by_value",
)
_CTX = ToolContext("run1", "org1", "inv-1", "a1", "org1:run1:inv-1")
_FLAGS = "app.agents.agent_loop.knowledge_graph_policy.knowledge_graph_flags"


def _toolsets() -> MagicMock:
    registry = MagicMock()
    registry.get_all_toolsets.return_value = {
        "knowledgegraph": {"class": KnowledgeGraph, "isInternal": True, "description": "Knowledge graph", "essential": True,
                          "provider": "platform"},
    }
    return registry


def _context() -> AgentContext:
    graph = MagicMock()
    graph.serves = MagicMock(return_value=True)
    context = AgentContext(
        org_id="org-1", user_id="user-1", user_email="u@example.com", logger=MagicMock(),
        has_knowledge=True, agent_knowledge=[{"displayName": "Jira", "type": "JIRA", "connectorId": "jira-1"}],
        graph_provider=graph, config_service=MagicMock(),
    )
    context.tool_state.update({"graph_provider": graph, "org_id": "org-1", "entity_vector_store": MagicMock()})
    return context


async def _load(context: AgentContext, monkeypatch: pytest.MonkeyPatch, *, record_query: bool = True) -> tuple[Any, ToolRegistry, Any]:
    monkeypatch.delenv(ENTITY_SEARCH_TOOL_ENV_VAR, raising=False)
    flags = AsyncMock(return_value=KnowledgeGraphFlags(
        tools=True, people_and_companies=True, named_entities=True, record_query=record_query,
    ))
    run = types.SimpleNamespace(
        org_id="org-1", session_id="ses-1", run_id="run-1", tool_ids=(), mcp_instances=(), mcp_at_first_use=(),
    )
    env = types.SimpleNamespace(context=context, web_search_provider=None, granted_toolsets=(), unavailable=())
    registry = ToolRegistry()
    with patch(_FLAGS, flags), \
            patch("app.agents.registry.toolset_registry.get_toolset_registry", return_value=_toolsets()), \
            patch("app.agents.agent_loop.tool_loader.ClientFactoryRegistry.get_factory", return_value=None):
        sourced = await ToolsetSource().load(env, run, registry)  # type: ignore[arg-type]
    return sourced, registry, run


async def test_a_durable_run_answers_a_retired_listing_tool_it_is_not_offered(monkeypatch: pytest.MonkeyPatch) -> None:
    context = _context()
    sourced, registry, run = await _load(context, monkeypatch)
    by_name = {t.name: t for t in sourced}

    assert FIND_RECORDS in by_name and not by_name[FIND_RECORDS].hidden
    for name in RETIRED:
        # Declared as a record tool (it lists records, as find_records without totals or groups); granted to no one.
        assert by_name[name].hidden and by_name[name].grant is None and by_name[name].provenance == RECORDS_RULE
        assert registry.is_hidden(name) and not registry.has(name)

    catalog = build_catalog(run, registry, list(sourced))  # type: ignore[arg-type]
    offered = catalog.offered_names()
    assert FIND_RECORDS in offered and not set(RETIRED) & set(offered)
    effects = catalog.effects()
    assert set(RETIRED) <= set(effects), "the catalog gives each retired name its effect, so the port can run it"

    port = RegistryToolPort(registry, effects, integrity=catalog.integrity(), provenance=None)
    assert not set(RETIRED) & {s.name for s in port.schemas() or []}, "never listed to the model"
    assert FIND_RECORDS in {s.name for s in port.schemas() or []}
    for name in RETIRED:
        assert port.describe(name) is not None

    decided = context.tool_state[KNOWLEDGE_GRAPH_POLICY_STATE_KEY]
    assert decided.record_query


async def test_an_engine_run_is_not_granted_a_retired_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """The loop answers a saved call of a retired name; the engine's gateway lists what it grants, so it never does."""
    from app.harness.engines.durable import engine_grant

    sourced, registry, run = await _load(_context(), monkeypatch)
    catalog = build_catalog(run, registry, list(sourced))  # type: ignore[arg-type]
    granted = engine_grant(registry, catalog.effects(), lambda _effect: True)
    assert FIND_RECORDS in granted and not set(RETIRED) & set(granted)


async def test_a_retired_tool_call_reaches_the_merged_route(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.agents.actions.knowledge_graph.ops import merged_listings

    context = _context()
    sourced, registry, run = await _load(context, monkeypatch)
    catalog = build_catalog(run, registry, list(sourced))  # type: ignore[arg-type]
    routed = AsyncMock(return_value=(True, "merged answer"))
    monkeypatch.setattr(merged_listings, "find_records_for_entity", routed)
    port = RegistryToolPort(registry, catalog.effects(), integrity=catalog.integrity())

    done = await port.execute(
        ToolCall(id="c1", name="knowledgegraph__find_records_by_entity", arguments={"entity_id": "e-1"}), _CTX,
    )

    routed.assert_awaited_once()
    assert done.status == "ok" and "merged answer" in str(done.content)


async def test_with_record_query_off_no_retired_name_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    sourced, registry, _run = await _load(_context(), monkeypatch, record_query=False)
    names = {t.name for t in sourced}
    assert not any(t.hidden for t in sourced)
    assert FIND_RECORDS not in names and "knowledgegraph__find_records_by_entity" in names
    assert not any(registry.is_hidden(n) for n in RETIRED)


class _Settings:
    """The Labs settings blob an admin edits between attempts."""

    def __init__(self, flags: dict[str, bool]) -> None:
        self.flags = dict(flags)

    async def get_config(self, key: str, default: Any = None, **_: Any) -> Any:  # noqa: ANN401
        return {"featureFlags": dict(self.flags)}


async def _attempt(settings: _Settings, monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """One attempt's knowledge-graph surface: a fresh context, as every attempt builds its own."""
    monkeypatch.delenv(ENTITY_SEARCH_TOOL_ENV_VAR, raising=False)
    context = _context()
    context.tool_state["config_service"] = settings
    run = types.SimpleNamespace(
        org_id="org-1", session_id="ses-1", run_id="run-1", tool_ids=(), mcp_instances=(), mcp_at_first_use=(),
    )
    env = types.SimpleNamespace(context=context, web_search_provider=None, granted_toolsets=(), unavailable=())
    with patch("app.agents.registry.toolset_registry.get_toolset_registry", return_value=_toolsets()), \
            patch("app.agents.agent_loop.tool_loader.ClientFactoryRegistry.get_factory", return_value=None):
        sourced = await ToolsetSource().load(env, run, ToolRegistry())  # type: ignore[arg-type]
    return {f"{t.name}{'*' if t.hidden else ''}" for t in sourced}


async def test_a_flag_changed_between_attempts_leaves_the_runs_surface_as_admitted(monkeypatch: pytest.MonkeyPatch) -> None:
    """The three knowledge-graph flags are Labs stages a durable run's pin holds (``rollout.KNOWLEDGE_GRAPH_*``): an
    admin turning record query on, or the tools off, while a run waits changes the next run, not this one's tools."""
    from app.services.featureflag.platform_settings import bind_pinned_stages

    admitted = {"KNOWLEDGE_GRAPH_TOOLS": True, "KNOWLEDGE_GRAPH_PEOPLE_AND_COMPANIES": True,
                "KNOWLEDGE_GRAPH_RECORD_QUERY": False, "ENABLE_NAMED_ENTITY_EXTRACTION": False}
    bind_pinned_stages(admitted)
    try:
        first = await _attempt(_Settings(admitted), monkeypatch)
        flipped = _Settings({"KNOWLEDGE_GRAPH_TOOLS": False, "KNOWLEDGE_GRAPH_RECORD_QUERY": True})
        second = await _attempt(flipped, monkeypatch)
    finally:
        bind_pinned_stages(None)
    assert first == second
    assert "knowledgegraph__find_records_by_entity" in first and FIND_RECORDS not in first
    # The run admitted after the flip is offered the new surface.
    third = await _attempt(flipped, monkeypatch)
    assert FIND_RECORDS not in third and "knowledgegraph__find_records_by_entity" not in third  # tools off: none
