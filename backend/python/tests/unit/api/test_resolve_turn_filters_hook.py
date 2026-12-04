"""``_resolve_turn_filters`` hands the turn's filters to the chat extension's ``prepare_filters`` hook before it
returns them, for every kind of agent. The default hook returns them as they are."""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.api.routes.agent import _resolve_turn_filters
from app.modules.agents.chat_extension import ChatExtension

KNOWLEDGE = [{"connectorId": "app-1", "filters": {"recordGroups": []}}]


class _Recording(ChatExtension):
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def prepare_filters(self, filters, **context) -> dict:
        self.calls.append({"filters": dict(filters), **context})
        return {**filters, "added": ["x"]}


async def _resolve(agent_id: str, *, requested=None, **kwargs) -> object:
    graph = AsyncMock()
    prepare = AsyncMock(side_effect=lambda g, u, o, f, **kw: dict(f))
    with patch("app.api.routes.agent.prepare_turn_scope", prepare):
        return await _resolve_turn_filters(
            agent_id=agent_id, agent_knowledge=KNOWLEDGE, requested_filters=requested or {"apps": ["app-1"]},
            graph_provider=graph, caller_user_id="user-1", org_id="org-1", logger=logging.getLogger("test"), **kwargs,
        )


@pytest.mark.parametrize("agent_id", ["agentIdPlaceholder", "custom-agent-1"])
async def test_the_default_leaves_the_resolved_filters_untouched(agent_id: str) -> None:
    with patch("app.api.routes.agent.get_chat_extension", return_value=ChatExtension()):
        resolved = await _resolve(agent_id)
    identity = MagicMock()
    identity.prepare_filters = AsyncMock(side_effect=lambda filters, **_: filters)
    identity.prepare_requested_filters = AsyncMock(side_effect=lambda requested, **_: requested)
    with patch("app.api.routes.agent.get_chat_extension", return_value=identity):
        expected = await _resolve(agent_id)
    assert resolved == expected
    assert "added" not in resolved


@pytest.mark.parametrize("agent_id", ["agentIdPlaceholder", "custom-agent-1"])
async def test_the_hook_is_called_once_for_every_agent_and_its_result_is_the_turns_filters(agent_id: str) -> None:
    extension = _Recording()
    with patch("app.api.routes.agent.get_chat_extension", return_value=extension):
        resolved = await _resolve(agent_id, requested={"apps": ["app-1"], "recordsExact": ["m1"]})
    assert len(extension.calls) == 1
    call = extension.calls[0]
    assert call["agent_id"] == agent_id
    assert call["org_id"] == "org-1"
    assert call["caller_user_id"] == "user-1"
    assert call["requested_filters"] == {"apps": ["app-1"], "recordsExact": ["m1"]}
    assert call["filters"]["apps"] == ["app-1"]
    assert resolved["added"] == ["x"]


async def test_the_hook_runs_when_the_turn_does_not_search_knowledge() -> None:
    extension = _Recording()
    with patch("app.api.routes.agent.get_chat_extension", return_value=extension):
        resolved = await _resolve("custom-agent-1", searches_knowledge=False)
    assert len(extension.calls) == 1
    assert resolved["added"] == ["x"]
