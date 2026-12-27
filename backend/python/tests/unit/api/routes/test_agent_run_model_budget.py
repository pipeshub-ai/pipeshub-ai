"""An agent turn in a Private mode is budgeted for the model it runs on. The mode is resolved, and its endpoint
probed, for the requested model before the agent is read; a saved agent with its own model, or a request that names
one, runs another, whose budget the run must get."""

import json
import logging
from collections.abc import AsyncIterator
from contextlib import ExitStack
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agents.chat_modes.private_mode import ChatProfile
from app.ai_mode.budget import STARTING_BUDGETS
from app.ai_mode.contract import load_contract
from app.ai_mode.resolver import ResolvedMode
from tests.support.ai_mode_config import resolver_ready


def _profile() -> ChatProfile:
    contract = load_contract()
    resolved = ResolvedMode("gpu_large", contract.policy("gpu_large"), "stored", False, None, contract.version, {})
    return ChatProfile(resolved, STARTING_BUDGETS["gpu_large"])


async def _run(
    body: dict[str, Any], agent_models: list[Any], llm_config: dict[str, Any], llm_calls: list[dict] | None = None,
) -> tuple[dict, list]:
    from app.api.routes.agent import chat_stream

    captured: dict[str, Any] = {}
    budgeted_for: list[str | None] = []
    resolved_profile = _profile()
    rebudgeted = _profile()

    async def recording_loop(*_args: object, **kwargs: object) -> AsyncIterator[str]:
        captured.update(kwargs)
        return
        yield  # pragma: no cover - marks this an async generator

    async def budget_for_model(profile: ChatProfile, _config: object, model_key: str | None) -> ChatProfile:
        assert profile is resolved_profile
        budgeted_for.append(model_key)
        return rebudgeted

    async def get_llm_for_chat(*args: object, **kwargs: object) -> tuple[Any, dict[str, Any], dict]:
        if llm_calls is not None:
            llm_calls.append(dict(kwargs))
        return MagicMock(), llm_config, {}

    graph = AsyncMock()
    graph.check_agent_permission = AsyncMock(return_value={"can_edit": False, "role": "viewer"})
    services = {
        "graph_provider": graph, "retrieval_service": MagicMock(), "reranker_service": MagicMock(),
        "config_service": resolver_ready(AsyncMock()), "logger": logging.getLogger("agent-run-model-budget-test"),
    }
    request = MagicMock()
    request.body = AsyncMock(return_value=json.dumps({"query": "q", **body}).encode())
    request.headers = {}
    request.state.user = {"userId": "caller", "orgId": "o1"}
    assistant = {"_key": "agentIdPlaceholder", "name": "assistant", "knowledge": [], "toolsets": [],
                 "models": agent_models, "createdBy": "caller-key", "isServiceAccount": False}
    route_patches = {
        "get_services": {"new_callable": AsyncMock, "return_value": services},
        "_get_user_context": {"return_value": {"userId": "caller", "orgId": "o1"}},
        "_get_user_document": {"new_callable": AsyncMock, "return_value": {"email": "u@x.com", "_key": "caller-key"}},
        "_get_org_info": {"new_callable": AsyncMock, "return_value": {"orgId": "o1", "accountType": "individual"}},
        "get_llm_for_chat": {"new": get_llm_for_chat},
        "load_entity_vector_store": {"new_callable": AsyncMock, "return_value": None},
        "get_assistant_agent": {"new_callable": AsyncMock, "return_value": (assistant, {})},
        "resolve_web_search": {"new_callable": AsyncMock, "return_value": None},
        "run_agent_loop_stream": {"new": recording_loop},
        "chat_profile": {"new_callable": AsyncMock, "return_value": resolved_profile},
        "budget_for_model": {"new": budget_for_model},
    }
    with ExitStack() as stack:
        for target, kwargs in route_patches.items():
            stack.enter_context(patch(f"app.api.routes.agent.{target}", **kwargs))
        for target in (
            "app.services.featureflag.platform_settings.is_actions_enabled",
            "app.services.featureflag.platform_settings.is_user_context_enabled",
            "app.agents.mcp.service.is_mcp_enabled",
        ):
            stack.enter_context(patch(target, new_callable=AsyncMock, return_value=False))
        response = await chat_stream(request, "agentIdPlaceholder")
        chunks = [chunk async for chunk in response.body_iterator]
    body_text = "".join(c.decode() if isinstance(c, bytes) else str(c) for c in chunks)
    assert captured, f"the agent loop never ran: {body_text[:500]}"
    assert captured["chat_profile"] is (rebudgeted if budgeted_for else resolved_profile)
    return captured, budgeted_for


@pytest.mark.asyncio
class TestTheRunIsBudgetedForItsModel:
    async def test_a_saved_agents_own_model_gets_its_budget(self) -> None:
        _, budgeted_for = await _run({}, [{"modelKey": "agent-model"}], {"modelKey": "agent-model"})
        assert budgeted_for == ["agent-model"]

    async def test_a_model_picked_by_name_gets_its_budget(self) -> None:
        _, budgeted_for = await _run({"modelName": "small-model"}, [], {"modelKey": "small-key"})
        assert budgeted_for == ["small-key"]

    async def test_the_requested_model_keeps_the_budget_already_resolved(self) -> None:
        _, budgeted_for = await _run({"modelKey": "asked"}, [{"modelKey": "agent-model"}], {"modelKey": "asked"})
        assert budgeted_for == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("asked", "built_with"), [(None, "high"), ("low", "low")])
async def test_the_modes_reasoning_default_applies_when_none_is_asked(asked: str | None, built_with: str) -> None:
    # gpu_large's policy thinks by default (`high`); an effort the request names is kept.
    calls: list[dict] = []
    body = {"modelKey": "asked", **({"reasoningEffort": asked} if asked else {})}
    await _run(body, [], {"modelKey": "asked"}, llm_calls=calls)
    assert calls and calls[0]["reasoning_effort"] == built_with
