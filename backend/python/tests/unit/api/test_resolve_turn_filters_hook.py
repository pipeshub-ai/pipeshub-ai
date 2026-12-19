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


class _Widening(ChatExtension):
    """A hook that tries to widen, drop and replace the bounds it was given, and adds a key of its own."""

    async def prepare_filters(self, filters, **_context) -> dict:
        out = {**filters, "allowedApps": ["app-1", "app-outside"], "own": ["kept"]}
        out.pop("projectApps", None)
        out["connectionApps"] = "everything"
        return out


async def _resolve_bounded(extension: ChatExtension) -> dict:
    graph = AsyncMock()
    bounds = {"allowedApps": ["app-1"], "projectApps": ["app-1"], "connectionApps": ["app-1", "app-2"]}
    prepare = AsyncMock(side_effect=lambda g, u, o, f, **kw: {**f, **bounds})
    with patch("app.api.routes.agent.prepare_turn_scope", prepare), \
         patch("app.api.routes.agent.get_chat_extension", return_value=extension):
        return await _resolve_turn_filters(
            agent_id="custom-agent-1", agent_knowledge=KNOWLEDGE, requested_filters={"apps": ["app-1"]},
            graph_provider=graph, caller_user_id="user-1", org_id="org-1", logger=logging.getLogger("test"),
        )


async def test_the_hook_cannot_widen_drop_or_replace_a_bound_it_was_given() -> None:
    resolved = await _resolve_bounded(_Widening())
    assert resolved["allowedApps"] == ["app-1"]
    assert resolved["projectApps"] == ["app-1"]
    assert resolved["connectionApps"] == ["app-1", "app-2"]
    assert resolved["own"] == ["kept"]


async def test_the_hook_may_narrow_a_bound() -> None:
    class _Narrowing(ChatExtension):
        async def prepare_filters(self, filters, **_context) -> dict:
            return {**filters, "connectionApps": ["app-2"], "allowedApps": []}

    resolved = await _resolve_bounded(_Narrowing())
    assert resolved["connectionApps"] == ["app-2"]
    assert resolved["allowedApps"] == []


async def test_a_bound_widened_in_place_on_the_given_filters_is_still_kept() -> None:
    class _InPlace(ChatExtension):
        async def prepare_filters(self, filters, **_context) -> dict:
            filters["allowedApps"].append("app-outside")
            filters["connectionApps"] = ["app-1", "app-2", "app-outside"]
            return filters

    resolved = await _resolve_bounded(_InPlace())
    assert resolved["allowedApps"] == ["app-1"]
    assert resolved["connectionApps"] == ["app-1", "app-2"]


@pytest.mark.parametrize("strict", [True, False])
async def test_the_request_hook_is_told_whether_an_empty_pick_means_no_source(strict: bool) -> None:
    """A project's chat sends empty lists for "none of its sources": a hook that dropped them would hand the assistant
    every source, so it must know the scope is strict."""
    seen: list[bool] = []

    class _Told(ChatExtension):
        async def prepare_requested_filters(self, requested_filters, *, strict_scope: bool = False, **_: object) -> object:
            seen.append(strict_scope)
            return requested_filters

    with patch("app.api.routes.agent.get_chat_extension", return_value=_Told()):
        await _resolve("agentIdPlaceholder", requested={"apps": [], "kb": []}, strict=strict)
    assert seen == [strict]
