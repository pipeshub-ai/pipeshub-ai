"""What an OAuth token or PAT is offered on a chat turn follows its scopes, not only the route's.

``conversation:chat`` admits the universal assistant. Acting in the user's connected apps takes ``agent:execute``
(as on the MCP endpoint), and writing skills takes ``skill:write`` (as on the skills API).
"""
from __future__ import annotations

import json
import logging
from contextlib import ExitStack
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agent_loop_lib.tools.registry import ToolRegistry
from app.agents.agent_loop.context import AgentContext
from app.agents.agent_loop.skills_wiring import may_learn_from, register_skill_tools
from app.api.middlewares.token_policy import AuthTokenType, token_lacks_scope
from tests.support.agent_versions import versions_beside
from tests.support.ai_mode_config import resolver_ready

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

ORG = "o1"
ASSISTANT = "agentIdPlaceholder"
SESSION = {"userId": "caller", "orgId": ORG}
READ_SKILL_TOOLS = {"skills_list", "load_skill", "load_skill_resource", "skill_search"}


def _token(*scopes: str) -> dict[str, Any]:
    return {**SESSION, "isOAuth": True, "oauthScopes": ["conversation:chat", *scopes]}


@pytest.fixture(autouse=True)
def _agent_versions(monkeypatch: pytest.MonkeyPatch) -> None:
    versions_beside(monkeypatch, "app.api.routes.agent")


def test_only_oauth_tokens_and_pats_are_held_to_scopes() -> None:
    assert token_lacks_scope(_token(), "agent:execute")
    assert not token_lacks_scope(_token("agent:execute"), "agent:execute")
    assert not token_lacks_scope(SESSION, "agent:execute")
    assert not token_lacks_scope({"token_type": AuthTokenType.SCOPED.value}, "agent:execute")


async def _turn(user: dict[str, Any], body: dict[str, Any] | None = None) -> tuple[dict[str, Any], AsyncMock]:
    """Run chat_stream for the assistant; return the query_info the agent loop got, and ``get_assistant_agent``."""
    from app.api.routes.agent import chat_stream

    captured: dict[str, Any] = {}

    async def _recording_loop(query_info: dict, *_args: object, **_kwargs: object) -> AsyncIterator[str]:
        captured.update(query_info)
        return
        yield  # pragma: no cover - marks this an async generator

    services = {
        "graph_provider": AsyncMock(),
        "retrieval_service": MagicMock(),
        "reranker_service": MagicMock(),
        "config_service": resolver_ready(AsyncMock()),
        "logger": logging.getLogger("agent-token-scope-test"),
    }
    request = MagicMock()
    request.body = AsyncMock(return_value=json.dumps({"query": "q", **(body or {})}).encode())
    request.headers = {}
    request.state.user = user
    request.app.state.toolset_registry = MagicMock()
    assistant = AsyncMock(return_value=({
        "knowledge": [], "models": [],
        "toolsets": [{"instanceId": "i1", "name": "slack", "tools": [{"name": "send_message", "fullName": "slack.send_message"}]}],
        "mcpServers": [{"instanceId": "m1", "name": "Notes", "typeId": "notes", "tools": []}],
        "apiToolsetTools": ["i2:create_ticket"],
    }, {}))
    readiness = MagicMock(
        can_send=True, toolset_configs={}, mcp_server_configs={}, configured_toolsets=None,
        configured_mcp_servers=None, unavailable_tools=[],
    )

    route_patches = [
        ("get_services", {"new_callable": AsyncMock, "return_value": services}),
        ("_get_user_context", {"return_value": {"userId": "caller", "orgId": ORG}}),
        ("_get_user_document", {"new_callable": AsyncMock, "return_value": {"email": "u@x.com", "_key": "k"}}),
        ("_get_org_info", {"new_callable": AsyncMock, "return_value": {"orgId": ORG, "accountType": "enterprise"}}),
        ("get_llm_for_chat", {"new_callable": AsyncMock, "return_value": (MagicMock(), {}, {})}),
        ("load_entity_vector_store", {"new_callable": AsyncMock, "return_value": None}),
        ("get_assistant_agent", {"new": assistant}),
        ("compute_agent_readiness", {"new_callable": AsyncMock, "return_value": readiness}),
        ("resolve_web_search", {"new_callable": AsyncMock, "return_value": None}),
        ("web_search_switched_off", {"new_callable": AsyncMock, "return_value": False}),
        ("run_agent_loop_stream", {"new": _recording_loop}),
    ]
    flags = {
        "app.services.featureflag.platform_settings.is_actions_enabled": True,
        "app.services.featureflag.platform_settings.is_user_context_enabled": False,
        "app.agents.mcp.service.is_mcp_enabled": True,
    }
    with ExitStack() as stack:
        for target, kwargs in route_patches:
            stack.enter_context(patch(f"app.api.routes.agent.{target}", **kwargs))
        for target, value in flags.items():
            stack.enter_context(patch(target, new_callable=AsyncMock, return_value=value))
        response = await chat_stream(request, ASSISTANT)
        [chunk async for chunk in response.body_iterator]
    assert captured, "the agent loop never ran"
    return captured, assistant


@pytest.mark.parametrize("body", [None, {"tools": ["slack.send_message", "i2:create_ticket"]}])
async def test_a_token_without_agent_execute_gets_no_connected_tools_and_reads_no_credentials(
    body: dict[str, Any] | None,
) -> None:
    query_info, assistant = await _turn(_token("skill:write"), body)

    assert query_info["toolsets"] == query_info["mcpServers"] == query_info["apiToolsetTools"] == []
    kwargs = assistant.await_args.kwargs
    assert (kwargs["actions_enabled"], kwargs["mcp_enabled"], kwargs["api_toolsets"]) == (False, False, False)


@pytest.mark.parametrize("user", [SESSION, _token("agent:execute")], ids=["session", "agent:execute"])
async def test_a_session_or_an_executing_token_keeps_its_connected_tools(user: dict[str, Any]) -> None:
    query_info, _ = await _turn(user)

    assert [t["name"] for t in query_info["toolsets"]] == ["slack"]
    assert [s["name"] for s in query_info["mcpServers"]] == ["Notes"]
    assert query_info["apiToolsetTools"] == ["i2:create_ticket"]


@pytest.mark.parametrize(
    ("user", "writes"),
    [(SESSION, True), (_token("skill:write"), True), (_token("agent:execute"), False)],
    ids=["session", "skill:write", "no-skill:write"],
)
async def test_the_turn_says_whether_it_may_write_skills(user: dict[str, Any], writes: bool) -> None:
    query_info, _ = await _turn(user)

    assert query_info["canWriteSkills"] is writes


@pytest.mark.parametrize("writable", [True, False])
def test_skill_manage_is_registered_only_for_a_run_that_may_write(writable: bool) -> None:
    registry = ToolRegistry()

    register_skill_tools(registry, MagicMock(), writable=writable)

    assert set(registry.names()) == READ_SKILL_TOOLS | ({"skill_manage"} if writable else set())


def test_the_context_carries_the_answer_and_learning_obeys_it() -> None:
    assert AgentContext.from_chat_state({}).can_write_skills
    context = AgentContext.from_chat_state({"can_write_skills": False})

    assert not context.can_write_skills
    assert not may_learn_from(context)()
