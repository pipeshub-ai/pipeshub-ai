"""The assistant's knowledge sources are the connectors of the request's org the user passes the gate for.

The list comes from ``get_gated_apps(user_key, org_id)``: the same gate the search's access check reads, bound to the
org of the request, so the assistant searches exactly the connectors the gate admits.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import Connectors


def _graph(gated: list[dict], user_apps: list[dict] | None = None) -> AsyncMock:
    graph = AsyncMock()
    graph.get_user_by_user_id = AsyncMock(return_value={"_key": "uk1"})
    graph.list_user_knowledge_bases = AsyncMock(return_value=([], 0, None))
    graph.get_gated_apps = AsyncMock(return_value=gated)
    # A different answer here would show if the list were still read from the org-less lookup.
    graph.get_user_apps = AsyncMock(return_value=user_apps if user_apps is not None else [])
    return graph


async def _knowledge(graph: AsyncMock, org_id: str = "org-1") -> list[dict]:
    from app.api.routes.agent import get_assistant_agent

    with patch("app.api.routes.toolsets.get_authenticated_toolsets", new_callable=AsyncMock, return_value=([], {})):
        agent, _ = await get_assistant_agent(
            "u1", org_id, AsyncMock(), graph, None, MagicMock(), actions_enabled=False, mcp_enabled=False,
        )
    return agent.get("knowledge", [])


@pytest.mark.asyncio
async def test_the_knowledge_sources_are_the_gated_connectors_of_the_request_org() -> None:
    graph = _graph(
        gated=[{"id": "c1", "name": "Wiki", "type": "WIKI"}, {"id": "c2", "name": "Drive", "type": "DRIVE"}],
        user_apps=[{"id": "c1", "name": "Wiki", "type": "WIKI"}],
    )
    knowledge = await _knowledge(graph)
    assert [k["connectorId"] for k in knowledge] == ["c1", "c2"]
    graph.get_gated_apps.assert_awaited_once_with("uk1", "org-1")


@pytest.mark.asyncio
async def test_the_gate_is_asked_for_the_request_org_only() -> None:
    graph = _graph(gated=[])
    assert await _knowledge(graph, org_id="org-2") == []
    graph.get_gated_apps.assert_awaited_once_with("uk1", "org-2")


@pytest.mark.asyncio
async def test_collections_in_the_gate_are_not_listed_as_connectors() -> None:
    graph = _graph(gated=[{"id": "c1", "name": "Wiki", "type": "WIKI"},
                          {"id": "k1", "name": "Notes", "type": Connectors.KNOWLEDGE_BASE.value}])
    assert [k["connectorId"] for k in await _knowledge(graph)] == ["c1"]


@pytest.mark.asyncio
async def test_a_failed_gate_read_keeps_the_knowledge_bases() -> None:
    graph = _graph(gated=[])
    graph.list_user_knowledge_bases = AsyncMock(return_value=([{"id": "kb1", "name": "Team notes"}], 1, None))
    graph.get_gated_apps = AsyncMock(side_effect=RuntimeError("graph store unreachable"))
    knowledge = await _knowledge(graph)
    assert [(k["connectorId"], k["type"]) for k in knowledge] == [("kb1", Connectors.KNOWLEDGE_BASE.value)]
