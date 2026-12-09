"""The assistant's agent-mode turn that a Private mode runs as a quick search: it reaches the chat route as an
agent-mode turn (so the caller's capabilities and the workspace's agent instructions hold), and only for a caller who
is still a live person."""

import json
import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.agents.chat_modes.private_mode import ChatProfile
from app.ai_mode.budget import STARTING_BUDGETS
from app.ai_mode.contract import load_contract
from app.ai_mode.resolver import ResolvedMode
from tests.support.ai_mode_config import resolver_ready


def _cpu() -> ChatProfile:
    contract = load_contract()
    return ChatProfile(ResolvedMode("cpu", contract.policy("cpu"), "stored", False, None, contract.version, {}),
                       STARTING_BUDGETS["cpu"])


async def _quick(user_doc: dict[str, Any]) -> tuple[object, dict[str, Any]]:
    from app.api.routes.agent import chat_stream

    seen: dict[str, Any] = {}

    async def chat_turn(*, query_info: object, **_: object):  # noqa: ANN202
        seen["query"] = query_info
        yield "data: done\n\n"

    services = {
        "graph_provider": AsyncMock(), "retrieval_service": MagicMock(), "reranker_service": MagicMock(),
        "config_service": resolver_ready(AsyncMock()), "logger": logging.getLogger("assistant-quick-path-test"),
    }
    request = MagicMock()
    request.body = AsyncMock(return_value=json.dumps(
        {"query": "q", "chatMode": "agent", "agentCapabilities": {"internalSearch": False}},
    ).encode())
    request.headers = {}
    request.state.user = {"userId": "caller", "orgId": "o1"}
    with patch("app.api.routes.agent.get_services", new=AsyncMock(return_value=services)), \
         patch("app.api.routes.agent._get_user_context", return_value={"userId": "caller", "orgId": "o1"}), \
         patch("app.api.routes.agent.chat_profile", new=AsyncMock(return_value=_cpu())), \
         patch("app.api.routes.agent.get_user_or_503", new=AsyncMock(return_value=user_doc)), \
         patch("app.api.routes.chatbot._generate_chat_stream_via_agent_loop", new=chat_turn):
        response = await chat_stream(request, "agentIdPlaceholder")
        _ = [chunk async for chunk in response.body_iterator]
    return response, seen


@pytest.mark.asyncio
class TestTheAssistantsQuickPath:
    async def test_it_reaches_the_chat_route_as_an_agent_turn_with_its_capabilities(self) -> None:
        _, seen = await _quick({"_key": "caller-key", "email": "u@x.com", "isActive": True})
        assert seen["query"].chatMode == "agent"
        assert seen["query"].agentCapabilities == {"internalSearch": False}

    async def test_a_switched_off_caller_is_refused_before_the_turn(self) -> None:
        with pytest.raises(HTTPException) as refused:
            await _quick({"_key": "caller-key", "email": "u@x.com", "isActive": False})
        assert refused.value.status_code == 403
