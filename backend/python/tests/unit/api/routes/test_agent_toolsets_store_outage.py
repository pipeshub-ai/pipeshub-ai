"""A config-store outage while a chat assembles its toolsets fails the turn (503).

It must never read as "no toolsets": the turn would run without the user's tools and look healthy.
Driven through the real ``get_authenticated_toolsets``, ``get_assistant_agent`` and ``chat_stream``.
"""
from __future__ import annotations

import json
import logging
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.api.routes.agent import chat_stream, get_assistant_agent
from app.api.routes.toolsets import get_authenticated_toolsets
from app.config.configuration_service import ConfigStoreUnavailable
from app.utils.encryption.encryption_service import SecretUnavailable

from app.api.routes.toolsets import _get_instances_path

ORG = "o1"
_INSTANCES = _get_instances_path(ORG)
LOG = logging.getLogger("toolsets-outage-test")
INSTANCE = {"_id": "i1", "orgId": ORG, "toolsetType": "slack", "instanceName": "s"}


def _config(instances: object, *, error: Exception | None = None) -> MagicMock:
    cs = MagicMock()

    async def get_config(path: str, default: object = None, **_kw: object) -> object:
        if error is not None and path == _INSTANCES:
            raise error
        return instances if path == _INSTANCES else default

    cs.get_config = AsyncMock(side_effect=get_config)
    cs.list_keys_in_directory = AsyncMock(return_value=[])
    return cs


def _outage() -> ConfigStoreUnavailable:
    return ConfigStoreUnavailable("/services/toolsets/instances/o1", read=True)


@pytest.mark.parametrize("error", [_outage(), SecretUnavailable("/services/toolsets", "tag_failure")])
async def test_authenticated_toolsets_raise_on_store_failure(error: Exception) -> None:
    with pytest.raises(type(error)):
        await get_authenticated_toolsets("u1", ORG, _config([], error=error), MagicMock())


@pytest.mark.parametrize("error", [_outage(), SecretUnavailable("/services/toolsets", "tag_failure")])
async def test_credential_read_failure_is_raised_not_unauthenticated(error: Exception) -> None:
    cs = _config([INSTANCE])
    plain = cs.get_config.side_effect

    async def get_config(path: str, default: object = None, **kw: object) -> object:
        if path != _INSTANCES:
            raise error
        return await plain(path, default, **kw)

    cs.get_config = AsyncMock(side_effect=get_config)
    with pytest.raises(type(error)):
        await get_authenticated_toolsets("u1", ORG, cs, MagicMock())


async def test_authenticated_toolsets_no_instances_is_empty() -> None:
    assert await get_authenticated_toolsets("u1", ORG, _config([]), MagicMock()) == ([], {})


async def _assistant(config_service: MagicMock) -> tuple[dict, dict]:
    graph = AsyncMock()
    graph.list_user_knowledge_bases = AsyncMock(return_value=([], 0, None))
    graph.get_user_apps = AsyncMock(return_value=[])
    with patch("app.services.featureflag.platform_settings.is_actions_enabled",
               new_callable=AsyncMock, return_value=True), \
         patch("app.services.featureflag.platform_settings.is_api_toolsets_enabled",
               new_callable=AsyncMock, return_value=False), \
         patch("app.agents.mcp.service.is_mcp_enabled", new_callable=AsyncMock, return_value=False):
        return await get_assistant_agent(
            "u1", ORG, config_service, graph, MagicMock(), LOG,
            actions_enabled=True, mcp_enabled=False, user_doc={"_key": "u1", "id": "u1"},
        )


@pytest.mark.parametrize("error", [_outage(), SecretUnavailable("/services/toolsets", "tag_failure")])
async def test_assistant_agent_raises_on_store_failure(error: Exception) -> None:
    with pytest.raises(type(error)):
        await _assistant(_config([], error=error))


async def test_assistant_agent_without_instances_has_no_toolsets() -> None:
    agent, auth = await _assistant(_config([]))
    assert agent["toolsets"] == [] and auth == {}


async def _chat(config_service: MagicMock) -> tuple[list[str], str]:
    ran: list[str] = []

    async def loop(*_a: object, **_k: object):  # noqa: ANN202
        ran.append("turn")
        return
        yield  # pragma: no cover

    graph = AsyncMock()
    graph.list_user_knowledge_bases = AsyncMock(return_value=([], 0, None))
    graph.get_user_apps = AsyncMock(return_value=[])
    services = {"graph_provider": graph, "retrieval_service": MagicMock(), "reranker_service": MagicMock(),
                "config_service": config_service, "logger": LOG}
    request = MagicMock()
    request.body = AsyncMock(return_value=json.dumps({"query": "hi"}).encode())
    request.headers = {}
    request.app.state.toolset_registry = MagicMock()
    patches = [
        ("app.api.routes.agent.get_services", {"new_callable": AsyncMock, "return_value": services}),
        ("app.api.routes.agent._get_user_context", {"return_value": {"userId": "u1", "orgId": ORG}}),
        ("app.api.routes.agent._get_user_document", {"new_callable": AsyncMock,
                                                     "return_value": {"email": "u@x.com", "_key": "u1"}}),
        ("app.api.routes.agent._get_org_info", {"new_callable": AsyncMock,
                                                "return_value": {"orgId": ORG, "accountType": "individual"}}),
        ("app.api.routes.agent.get_llm_for_chat", {"new_callable": AsyncMock,
                                                   "return_value": (MagicMock(), {}, {})}),
        ("app.api.routes.agent.load_entity_vector_store", {"new_callable": AsyncMock, "return_value": None}),
        ("app.api.routes.agent.resolve_web_search", {"new_callable": AsyncMock, "return_value": None}),
        ("app.api.routes.agent.run_agent_loop_stream", {"new": loop}),
        ("app.services.featureflag.platform_settings.is_actions_enabled",
         {"new_callable": AsyncMock, "return_value": True}),
        ("app.services.featureflag.platform_settings.is_api_toolsets_enabled",
         {"new_callable": AsyncMock, "return_value": False}),
        ("app.services.featureflag.platform_settings.is_user_context_enabled",
         {"new_callable": AsyncMock, "return_value": False}),
        ("app.agents.mcp.service.is_mcp_enabled", {"new_callable": AsyncMock, "return_value": False}),
    ]
    with ExitStack() as stack:
        for target, kw in patches:
            stack.enter_context(patch(target, **kw))
        response = await chat_stream(request, "agentIdPlaceholder")
        body = "".join([c if isinstance(c, str) else c.decode() async for c in response.body_iterator])
    return ran, body


async def test_chat_turn_does_not_run_when_toolsets_store_is_down() -> None:
    ran, body = await _chat(_config([], error=_outage()))
    assert ran == []
    assert "RUN_ERROR" in body and "settings store couldn't be reached" in body


async def test_chat_turn_runs_when_toolsets_load() -> None:
    ran, body = await _chat(_config([]))
    assert ran == ["turn"]
    assert "RUN_ERROR" not in body


# --- MCP servers and personal toolset instances -------------------------------------------------------------------


async def _assistant_with_mcp(cs: MagicMock) -> tuple[dict, dict]:
    graph = AsyncMock()
    graph.list_user_knowledge_bases = AsyncMock(return_value=([], 0, None))
    graph.get_user_apps = AsyncMock(return_value=[])
    with patch("app.services.featureflag.platform_settings.is_api_toolsets_enabled",
               new_callable=AsyncMock, return_value=False):
        return await get_assistant_agent(
            "u1", ORG, cs, graph, MagicMock(), LOG,
            actions_enabled=False, mcp_enabled=True, user_doc={"_key": "u1", "id": "u1"},
        )


@pytest.mark.parametrize("error", [_outage(), SecretUnavailable("/services/mcp", "tag_failure")])
async def test_assistant_agent_raises_when_mcp_instances_cannot_be_read(error: Exception) -> None:
    """The MCP instance read itself fails (the real resolver and loader run): the turn fails."""
    cs = _config([])

    async def get_config(path: str, default: object = None, **_kw: object) -> object:
        raise error

    async def list_keys(prefix: str) -> list[str]:
        return ["/services/mcp/instances/m1"]

    cs.get_config = AsyncMock(side_effect=get_config)
    cs.list_keys_in_directory = AsyncMock(side_effect=list_keys)
    with pytest.raises(type(error)):
        await _assistant_with_mcp(cs)


@pytest.mark.parametrize("error", [_outage(), SecretUnavailable("/services/mcp", "tag_failure")])
async def test_mcp_credential_read_failure_is_raised_not_unauthenticated(error: Exception) -> None:
    from app.agents.mcp.service import get_authenticated_mcp_servers

    inst = {"_id": "m1", "orgId": ORG, "name": "m", "authMode": "api_token", "createdBy": "u1"}
    cs = _config([])
    cs.get_config = AsyncMock(side_effect=error)
    with pytest.raises(type(error)):
        await get_authenticated_mcp_servers("u1", cs, [inst])


async def test_assistant_agent_with_no_mcp_instances_has_none() -> None:
    agent, _ = await _assistant_with_mcp(_config([]))
    assert agent["mcpServers"] == []


async def test_personal_toolset_listing_outage_is_raised_not_empty() -> None:
    from app.agents import toolset_store

    cs = _config([])
    cs.list_keys_in_directory = AsyncMock(side_effect=ConnectionError("etcd down"))
    with pytest.raises(ConfigStoreUnavailable):
        await toolset_store.load_user_instances(cs, ORG, "u1")


async def test_personal_toolset_record_outage_is_raised_not_skipped() -> None:
    from app.agents import toolset_store

    cs = _config([])
    cs.list_keys_in_directory = AsyncMock(return_value=["/k1"])
    cs.get_config = AsyncMock(side_effect=_outage())
    with pytest.raises(ConfigStoreUnavailable):
        await toolset_store.load_user_instances(cs, ORG, "u1")


@pytest.mark.parametrize("error", [_outage(), SecretUnavailable("/services/toolsets", "tag_failure")])
async def test_chat_toolsets_raise_when_personal_listing_fails(error: Exception) -> None:
    cs = _config([])
    cs.list_keys_in_directory = AsyncMock(side_effect=error)
    with pytest.raises(type(error)):
        await get_authenticated_toolsets("u1", ORG, cs, MagicMock())
