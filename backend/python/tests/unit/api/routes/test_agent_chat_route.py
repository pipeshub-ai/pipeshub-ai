"""Agent chat routes (`POST /{agent_id}/chat/stream` and `POST /{agent_id}/chat`)
driven through the real FastAPI app.

The graph database and config store are in-memory stand-ins
(`tests/support/agent_routes.py`). Two things are replaced at their edge: the
LLM factory (`get_llm_for_chat`, which would build a network client) and the
agent loop (`run_agent_loop_stream`, which would call that LLM). The fake loop
records what the route handed it and answers with frames built by the real
AG-UI formatter, serialised exactly as `stream_bridge.py` writes them.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, NoReturn
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agents.actions.storage_search.storage_search import StoragePatternMatch
from app.agents.agent_loop.error_classification import classify_exception
from app.agents.agent_loop.protocol.formatter import AGUI_FORMATTER
from app.connectors.core.base.data_processor.permission_sync_gate import (
    PERMISSION_SYNC_LICENCE_KEY,
)
from app.harness.credentials.sources import ToolsetSecretSource
from app.harness.credentials.tool_credentials import (
    REF_KEY,
    mcp_reference,
    scope_of,
    toolset_reference,
)
from app.utils.llm import LLM_MISSING_FOR_CHAT
from app.utils.logger import log_record_fields
from tests.support.agent_routes import (
    AGENTS,
    FakeConfigService,
    InMemoryGraph,
    as_user,
    make_client,
    user_key,
)
from tests.support.ai_mode_config import resolver_ready
from tests.unit.harness.credentials.support import owned_toolsets

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from fastapi.testclient import TestClient
    from httpx import Response


def _resolved(config: object, reference: dict[str, Any]) -> Any:  # noqa: ANN401
    """The record a toolset reference names, as the effect boundary resolves it (P2.4a)."""
    scope = scope_of(reference)
    assert scope is not None
    secret = asyncio.run(ToolsetSecretSource(config).read("org", scope))
    assert secret is not None
    return secret.material


def _sse(frames: list[dict[str, Any]]) -> list[str]:
    return [f"event: {f['event']}\ndata: {json.dumps(f['data'])}\n\n" for f in frames]


_CTX = SimpleNamespace(run_id="run-1", conversation_id="conv-1")


class FakeLoop:
    def __init__(self, frames: list[str] | None = None) -> None:
        self.frames = frames if frames is not None else _sse(
            AGUI_FORMATTER.answer_final(_CTX, completion_data={"answer": "42", "citations": []})
        )
        self.calls: list[dict[str, Any]] = []

    def __call__(self, query_info: dict, user_info: dict, *args: object, **kwargs: object) -> AsyncIterator[str]:
        self.calls.append({"query_info": query_info, "user_info": user_info, **kwargs})

        async def gen() -> AsyncIterator[str]:
            for frame in self.frames:
                yield frame
        return gen()


@pytest.fixture
def graph() -> InMemoryGraph:
    g = InMemoryGraph()
    g.add_agent("private", "alice", systemPrompt="be brief")
    g.add_agent("shared", "alice", share_with_org=True)
    g.add_agent("sa", "alice", share_with_org=True, isServiceAccount=True)
    return g


@pytest.fixture
def loop(monkeypatch) -> FakeLoop:
    fake = FakeLoop()
    monkeypatch.setattr("app.api.routes.agent.run_agent_loop_stream", fake)

    async def llm(*_a: object, **_k: object) -> tuple[object, dict, dict]:
        return object(), {"isMultimodal": False, "provider": "openai"}, {}
    monkeypatch.setattr("app.api.routes.agent.get_llm_for_chat", llm)
    return fake


def _frames(response: Response) -> list[tuple[str, dict]]:
    frames = []
    for block in response.text.split("\n\n"):
        if block.startswith("event: ") and "\ndata: " in block:
            event, data = block.split("\ndata: ", 1)
            frames.append((event[len("event: "):], json.loads(data)))
    return frames


def _run_error(response: Response) -> dict:
    for event, data in _frames(response):
        if event == "RUN_ERROR":
            return data
    raise AssertionError(f"no RUN_ERROR in {response.text!r}")


def _stream(client: TestClient, agent: str, caller: str, body: dict | None = None) -> Response:
    return client.post(
        f"/api/v1/agent/{agent}/chat/stream", headers=as_user(caller), json=body or {"query": "hi"},
    )


_RUN_ID = "7c2d3e4f-5a6b-4c7d-8e9f-0a1b2c3d4e5f"


def _turn_ends(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    """The route's own `agent_turn.end` lines (exits before the agent loop starts)."""
    return [
        {**log_record_fields(r), "level": r.levelno}
        for r in caplog.records if r.getMessage() == "agent_turn.end"
    ]


class TestChatStreamAccess:
    @pytest.mark.parametrize("caller,agent", [("bob", "private"), ("mallory", "shared")])
    def test_agent_outside_reach_reads_as_not_found(self, graph, loop, caller, agent) -> None:
        c, _ = make_client(graph)
        response = _stream(c, agent, caller)
        assert response.status_code == 404
        assert not loop.calls

    def test_colleague_can_chat_with_an_org_shared_agent(self, graph, loop) -> None:
        c, _ = make_client(graph)
        response = _stream(c, "shared", "bob")
        assert response.status_code == 200
        assert "RUN_FINISHED" in response.text
        (call,) = loop.calls
        assert call["user_info"]["userId"] == "u-bob"
        assert call["user_info"]["orgId"] == "org-1"

    def test_service_account_agent_of_another_org_reads_as_not_found(self, graph, loop) -> None:
        c, _ = make_client(graph)
        other = _stream(c, "sa", "mallory")
        missing = _stream(c, "missing", "mallory")
        assert other.status_code == missing.status_code == 404
        assert other.json() == missing.json()
        assert not loop.calls

    def test_service_account_chat_fails_rather_than_guess_the_caller(self, graph, loop) -> None:
        """A caller whose record cannot be read is never replaced by anyone else."""
        graph.fail("get_user_by_user_id")
        c, _ = make_client(graph)
        response = _stream(c, "sa", "bob", {"query": "hi", "callerDisplayName": "Bob B."})
        assert response.status_code == 503
        assert not loop.calls

    @pytest.mark.parametrize("agent", ["private", "shared"])
    def test_other_agents_set_no_artifact_owner(self, graph, loop, agent) -> None:
        c, _ = make_client(graph)
        caller = "alice" if agent == "private" else "bob"
        assert _stream(c, agent, caller).status_code == 200
        (call,) = loop.calls
        assert call["query_info"]["artifact_owner_user_id"] is None

    def test_service_account_creator_in_another_org_is_refused(self, graph, loop) -> None:
        graph.nodes["users"][user_key("alice")]["orgId"] = "org-2"
        c, _ = make_client(graph)
        assert _stream(c, "sa", "bob").status_code == 404
        assert not loop.calls

    def test_request_ids_are_ignored(self, graph, loop) -> None:
        c, _ = make_client(graph)
        response = _stream(c, "private", "bob", {"query": "hi", "userId": "u-alice", "orgId": "org-1"})
        assert response.status_code == 404


class TestChatStreamInput:
    def test_too_many_tools_is_rejected(self, graph, loop) -> None:
        c, _ = make_client(graph)
        response = _stream(c, "private", "alice", {"query": "hi", "tools": [f"t{i}" for i in range(1025)]})
        assert response.status_code == 400
        assert "maximum 1024 actions" in response.json()["detail"]

    def test_duplicate_run_id_is_a_conflict(self, graph, loop) -> None:
        import asyncio

        from app.agents.agent_loop.cancellation.registry import RunOwner

        c, container = make_client(graph)
        run_id = "9b2f1c3e-5d6a-4b7c-8d9e-0f1a2b3c4d5e"
        asyncio.run(container.registry.register(
            run_id, object(), RunOwner(user_id="u-alice", org_id="org-1", conversation_id=None),
        ))
        response = _stream(c, "private", "alice", {"query": "hi", "runId": run_id})
        assert response.status_code == 409

    def test_malformed_run_id_is_rejected_in_plain_words(self, graph, loop) -> None:
        c, _ = make_client(graph)
        response = _stream(c, "private", "alice", {"query": "hi", "runId": "not-a-uuid"})
        assert response.status_code == 400
        assert "Traceback" not in response.text

    def test_unknown_filter_key_is_rejected_with_the_allowed_keys(self, graph, loop) -> None:
        c, _ = make_client(graph)
        response = _stream(c, "private", "alice", {"query": "hi", "filters": {"connectors": ["x"]}})
        assert response.status_code == 400
        detail = response.json()["detail"]
        assert "Unknown filter key(s): connectors" in detail
        assert "Allowed keys: apps" in detail

    def test_missing_query_is_rejected(self, graph, loop) -> None:
        c, _ = make_client(graph)
        response = _stream(c, "private", "alice", {"limit": 3})
        assert response.status_code == 400


class TestChatFailuresBeforeTheAnswer:
    """What the person is told when the run cannot start: no chat model, or a failure of ours before the stream."""

    @pytest.fixture
    def no_model(self, monkeypatch, loop) -> FakeLoop:
        async def none(*_a: object, **_k: object) -> None:
            return None
        monkeypatch.setattr("app.api.routes.agent.get_llm_for_chat", none)
        return loop

    def test_no_chat_model_ends_the_stream_with_its_own_code(self, graph, no_model) -> None:
        c, _ = make_client(graph)
        response = _stream(c, "private", "alice")
        assert response.status_code == 200      # the headers were already out
        error = _run_error(response)
        assert (error["code"], error["message"]) == ("llm_not_configured", LLM_MISSING_FOR_CHAT)
        assert not no_model.calls

    def test_no_chat_model_without_streaming_is_a_424_with_its_code(self, graph, no_model) -> None:
        c, _ = make_client(graph)
        response = c.post("/api/v1/agent/private/chat", headers=as_user("alice"), json={"query": "hi"})
        assert response.status_code == 424
        body = response.json()
        assert (body["code"], body["message"]) == ("llm_not_configured", LLM_MISSING_FOR_CHAT)

    def test_an_unexpected_failure_before_the_stream_is_a_500_without_its_text(self, graph, loop, monkeypatch) -> None:
        async def broken(*_a: object, **_k: object) -> NoReturn:
            raise RuntimeError("vector store at 10.0.0.7 refused key sk-internal")
        monkeypatch.setattr("app.api.routes.agent.load_entity_vector_store", broken)
        c, _ = make_client(graph)
        response = _stream(c, "private", "alice")
        assert response.status_code == 500
        assert response.json()["detail"] == classify_exception(RuntimeError())[1]
        assert "10.0.0.7" not in response.text and "sk-internal" not in response.text
        assert not loop.calls


class TestChatStreamToolsets:
    def _with_toolset(self, graph: InMemoryGraph, agent: str) -> None:
        graph.add_node("agentToolsets", {"_key": "ts", "name": "jira", "displayName": "Jira", "instanceId": "inst-1"})
        graph.add_node("agentTools", {"_key": "t1", "name": "search", "fullName": "jira.search"})
        graph.add_node("agentTools", {"_key": "t2", "name": "create", "fullName": "jira.create"})
        graph.add_edge("agentHasToolset", {"_from": f"{AGENTS}/{agent}", "_to": "agentToolsets/ts"})
        graph.add_edge("toolsetHasTool", {"_from": "agentToolsets/ts", "_to": "agentTools/t1"})
        graph.add_edge("toolsetHasTool", {"_from": "agentToolsets/ts", "_to": "agentTools/t2"})

    def test_credentials_are_the_executing_users(self, graph, loop) -> None:
        self._with_toolset(graph, "shared")
        config = FakeConfigService(owned_toolsets({
            "/services/toolsets/inst-1/u-alice": {"isAuthenticated": True, "who": "alice"},
            "/services/toolsets/inst-1/u-bob": {"isAuthenticated": True, "who": "bob"},
        }, org_id="org"))
        c, _ = make_client(graph, config)
        response = _stream(c, "shared", "bob", {"query": "hi", "tools": ["jira.search"]})
        assert response.status_code == 200
        (call,) = loop.calls
        # A reference, never the record; it resolves to the executing user's record.
        assert call["query_info"]["toolsetConfigs"] == {"inst-1": toolset_reference("inst-1", "u-bob")}
        assert _resolved(config, call["query_info"]["toolsetConfigs"]["inst-1"])["who"] == "bob"
        (toolset,) = call["query_info"]["toolsets"]
        assert [t["fullName"] for t in toolset["tools"]] == ["jira.search"]

    def test_service_account_uses_the_agents_own_credentials(self, graph, loop) -> None:
        self._with_toolset(graph, "sa")
        config = FakeConfigService(owned_toolsets({
            "/services/toolsets/inst-1/sa": {"isAuthenticated": True, "who": "agent"},
            "/services/toolsets/inst-1/u-bob": {"isAuthenticated": True, "who": "bob"},
        }, org_id="org"))
        c, _ = make_client(graph, config)
        _stream(c, "sa", "bob")
        (call,) = loop.calls
        assert _resolved(config, call["query_info"]["toolsetConfigs"]["inst-1"])["who"] == "agent"

    @pytest.mark.usefixtures("agents_run_as_the_caller")
    def test_a_service_agent_runs_on_the_callers_own_credentials(self, graph, loop) -> None:
        self._with_toolset(graph, "sa")
        config = FakeConfigService({
            "/services/toolsets/inst-1/sa": {"isAuthenticated": True, "who": "agent"},
            "/services/toolsets/inst-1/u-bob": {"isAuthenticated": True, "who": "bob"},
        })
        c, _ = make_client(graph, config)
        _stream(c, "sa", "bob")
        (call,) = loop.calls
        # A reference to the caller's own record, resolved at the effect boundary, never the record.
        assert call["query_info"]["toolsetConfigs"]["inst-1"] == toolset_reference("inst-1", "u-bob")

    @pytest.mark.parametrize("stored,fragment", [
        (None, "not configured: 'Jira'"),
        ({"isAuthenticated": False}, "not authenticated: 'Jira'"),
    ])
    def test_unusable_credentials_stop_the_run_with_a_next_step(self, graph, loop, stored, fragment) -> None:
        self._with_toolset(graph, "private")
        config = FakeConfigService({"/services/toolsets/inst-1/u-alice": stored} if stored else {})
        c, _ = make_client(graph, config)
        response = _stream(c, "private", "alice")
        assert response.status_code == 200
        assert "RUN_ERROR" in response.text
        assert fragment in response.text
        assert "Workspace" in response.text
        assert not loop.calls

    def test_a_missing_toolset_stops_the_run_in_mains_words(self, graph, loop) -> None:
        self._with_toolset(graph, "private")
        c, _ = make_client(graph)

        error = _run_error(_stream(c, "private", "alice"))

        assert error["code"] == "toolset_config_missing"
        assert error["message"] == (
            "This agent requires the following actions to be set up — not configured: 'Jira'. "
            "Please connect your actions in Workspace → Actions before using this agent."
        )
        assert not loop.calls

    def test_everything_connected_sends_no_notice(self, graph, loop) -> None:
        self._with_toolset(graph, "private")
        config = FakeConfigService({"/services/toolsets/inst-1/u-alice": {"isAuthenticated": True}})
        c, _ = make_client(graph, config)
        response = _stream(c, "private", "alice")
        assert "tools_unavailable" not in response.text
        assert loop.calls[0]["query_info"]["unavailableTools"] == []

    @pytest.mark.usefixtures("agents_run_as_the_caller")
    def test_a_service_agent_the_caller_has_not_connected_still_stops_and_names_it(self, graph, loop) -> None:
        self._with_toolset(graph, "sa")
        # A credential kept under the agent's key never stands in for the caller's own.
        config = FakeConfigService({"/services/toolsets/inst-1/sa": {"isAuthenticated": True}})
        c, _ = make_client(graph, config)

        response = _stream(c, "sa", "bob")

        error = _run_error(response)
        assert error["code"] == "toolset_config_missing"
        assert error["message"] == (
            "This agent requires the following actions to be set up — not configured: 'Jira'. "
            "Please connect your actions in Workspace → Actions before using this agent."
        )
        assert error["details"] == {
            "agentId": "sa",
            "serviceAccount": False,
            "items": [{
                "kind": "toolset", "instanceId": "inst-1", "displayName": "Jira", "name": "jira",
                "problem": "not_configured", "authMode": None, "sharedCredential": False, "userCanConnect": True,
                "scope": "org",
            }],
            "servers": [],
        }
        assert not loop.calls

    @pytest.mark.parametrize("stored,counts", [(None, (1, 0)), ({"isAuthenticated": False}, (0, 1))])
    def test_the_stopped_run_logs_one_end_line_with_counts_not_names(
        self, graph, loop, caplog, stored, counts,
    ) -> None:
        self._with_toolset(graph, "private")
        config = FakeConfigService({"/services/toolsets/inst-1/u-alice": stored} if stored else {})
        c, _ = make_client(graph, config)
        with caplog.at_level(logging.INFO):
            _stream(c, "private", "alice", {"query": "hi", "runId": _RUN_ID})

        [end] = _turn_ends(caplog)
        assert (end["stop_reason"], end["error_class"], end["code"], end["run_id"], end["level"]) == (
            "error", "bad_request", "toolset_config_missing", _RUN_ID, logging.WARNING,
        )
        assert (end["missing"], end["unauthenticated"]) == counts
        assert not [r for r in caplog.records if "Jira" in r.getMessage()]

    def test_actions_flag_off_drops_every_toolset(self, graph, loop) -> None:
        from app.services.featureflag.platform_settings import PLATFORM_SETTINGS_KEY

        self._with_toolset(graph, "private")
        config = FakeConfigService({PLATFORM_SETTINGS_KEY: {"featureFlags": {"ENABLE_ACTIONS": False}}})
        c, _ = make_client(graph, config)
        _stream(c, "private", "alice")
        (call,) = loop.calls
        assert call["query_info"]["toolsets"] == []


class TestChatStreamMcpServers:
    """An MCP server the run can't use stops it with a frame the chat can act on."""

    def _attach(self, graph: InMemoryGraph, agent: str, instance_id: str = "inst-m", name: str = "GitHub") -> None:
        graph.add_node("agentMcpServers", {"_key": "ms", "instanceId": instance_id, "name": "github", "displayName": name})
        graph.add_edge("agentHasMcpServer", {"_from": f"{AGENTS}/{agent}", "_to": "agentMcpServers/ms"})

    def _config(self, **records: dict) -> FakeConfigService:
        from app.services.featureflag.platform_settings import PLATFORM_SETTINGS_KEY

        return FakeConfigService({PLATFORM_SETTINGS_KEY: {"featureFlags": {"ENABLE_MCP": True}}, **records})

    @staticmethod
    def _instance(**overrides: object) -> dict:
        return {
            "_id": "inst-m", "orgId": "org-1", "createdBy": "u-alice", "name": "GitHub", "transport": "streamable_http",
            "url": "https://mcp.example.com/mcp", "authMode": "oauth", "useAdminAuth": False, "scope": "org",
            **overrides,
        }

    def test_a_server_the_user_has_not_connected_is_named_with_its_sign_in(self, graph, loop, caplog) -> None:
        self._attach(graph, "private")
        c, _ = make_client(graph, self._config(**{"/services/mcp/instances/inst-m": self._instance()}))

        with caplog.at_level(logging.INFO):
            error = _run_error(_stream(c, "private", "alice"))

        assert error["code"] == "mcp_server_config_missing"
        assert error["message"] == (
            "This agent requires the following MCP servers to be set up — not authenticated: 'GitHub'. "
            "Please connect them in Workspace → MCP Servers before using this agent."
        )
        assert [(e["code"], e["unauthenticated"]) for e in _turn_ends(caplog)] == [("mcp_server_config_missing", 1)]
        details = dict(error["details"])
        # The chat's Connect buttons read `items`; main's fields are as they were.
        assert details.pop("items") == [{
            "kind": "mcp", "instanceId": "inst-m", "displayName": "GitHub", "name": "github",
            "problem": "not_authenticated", "authMode": "oauth", "sharedCredential": False, "userCanConnect": True,
            "scope": "org",
        }]
        assert details == {
            "agentId": "private",
            "serviceAccount": False,
            "servers": [{
                "instanceId": "inst-m", "name": "GitHub", "problem": "not_connected",
                "authMode": "oauth", "sharedCredential": False,
            }],
        }
        assert not loop.calls

    def test_a_connected_server_runs_with_the_users_own_credential(self, graph, loop) -> None:
        self._attach(graph, "shared")
        c, _ = make_client(graph, self._config(**{
            "/services/mcp/instances/inst-m": self._instance(),
            "/services/mcp/credentials/inst-m/u-bob": {"isAuthenticated": True, "who": "bob"},
            "/services/mcp/credentials/inst-m/u-alice": {"isAuthenticated": True, "who": "alice"},
        }))

        _stream(c, "shared", "bob")

        (call,) = loop.calls
        config = call["query_info"]["mcpServerConfigs"]["inst-m"]
        # A reference to the user's own credential, resolved when the session opens, never the record.
        assert config[REF_KEY] == mcp_reference("inst-m", "u-bob") and config["ownerId"] == "u-bob"
        assert call["query_info"]["unavailableTools"] == []

    def test_a_removed_server_is_marked_not_found(self, graph, loop) -> None:
        self._attach(graph, "private")
        c, _ = make_client(graph, self._config())

        error = _run_error(_stream(c, "private", "alice"))

        assert error["details"]["servers"] == [{"instanceId": "inst-m", "name": "GitHub", "problem": "not_found"}]
        assert not loop.calls

    def test_a_missing_shared_credential_is_flagged(self, graph, loop) -> None:
        self._attach(graph, "private")
        shared = self._instance(authMode="api_token", useAdminAuth=True)
        c, _ = make_client(graph, self._config(**{"/services/mcp/instances/inst-m": shared}))

        details = _run_error(_stream(c, "private", "alice"))["details"]
        (server,) = details["servers"]

        assert server["sharedCredential"] is True
        assert server["authMode"] == "api_token"
        assert details["items"][0]["userCanConnect"] is False

    @pytest.mark.usefixtures("agents_run_as_the_caller")
    def test_a_service_agent_stops_until_the_caller_connects_its_servers(self, graph, loop) -> None:
        self._attach(graph, "sa")
        c, _ = make_client(graph, self._config(**{
            "/services/mcp/instances/inst-m": self._instance(),
            # A credential kept for the agent never backs anyone's run.
            "/services/mcp/credentials/inst-m/sa": {"isAuthenticated": True},
        }))

        error = _run_error(_stream(c, "sa", "bob"))

        assert error["code"] == "mcp_server_config_missing"
        assert error["details"]["serviceAccount"] is False
        assert error["details"]["agentId"] == "sa"
        assert error["details"]["servers"] == [{
            "instanceId": "inst-m", "name": "GitHub", "problem": "not_connected",
            "authMode": "oauth", "sharedCredential": False,
        }]
        (item,) = error["details"]["items"]
        assert item["kind"] == "mcp" and item["userCanConnect"] is True
        assert not loop.calls

    @pytest.mark.usefixtures("agents_run_as_the_caller")
    def test_a_service_agent_runs_on_the_callers_own_server_credential(self, graph, loop) -> None:
        self._attach(graph, "sa")
        c, _ = make_client(graph, self._config(**{
            "/services/mcp/instances/inst-m": self._instance(),
            "/services/mcp/credentials/inst-m/sa": {"isAuthenticated": True, "who": "agent"},
            "/services/mcp/credentials/inst-m/u-bob": {"isAuthenticated": True, "who": "bob"},
        }))

        _stream(c, "sa", "bob")

        (call,) = loop.calls
        assert call["query_info"]["mcpServerConfigs"]["inst-m"]["ownerId"] == "u-bob"

    def test_a_service_account_agent_says_so(self, graph, loop) -> None:
        self._attach(graph, "sa")
        c, _ = make_client(graph, self._config(**{"/services/mcp/instances/inst-m": self._instance()}))

        error = _run_error(_stream(c, "sa", "bob"))

        assert error["details"]["serviceAccount"] is True
        assert error["details"]["agentId"] == "sa"


class TestChatStreamToolSwitches:
    """The composer's Actions switch (`agentCapabilities.actions`) covers toolsets, API toolsets and MCP servers:
    off keeps them all away from the run, whatever `tools` names; on never adds one the org or agent lacks."""

    def _with_both(self, graph: InMemoryGraph, agent: str) -> None:
        TestChatStreamToolsets()._with_toolset(graph, agent)
        TestChatStreamMcpServers()._attach(graph, agent)

    @staticmethod
    def _config(*, actions: bool = True, mcp: bool = True, toolset_connected: bool = True) -> FakeConfigService:
        from app.services.featureflag.platform_settings import PLATFORM_SETTINGS_KEY

        records: dict[str, Any] = {
            "/services/mcp/instances/inst-m": TestChatStreamMcpServers._instance(),
            "/services/mcp/credentials/inst-m/u-alice": {"isAuthenticated": True},
        }
        if toolset_connected:
            records["/services/toolsets/inst-1/u-alice"] = {"isAuthenticated": True}
        records = owned_toolsets(records, org_id="org") if toolset_connected else records
        return FakeConfigService({
            PLATFORM_SETTINGS_KEY: {"featureFlags": {"ENABLE_ACTIONS": actions, "ENABLE_MCP": mcp}}, **records,
        })

    def _run(self, graph: InMemoryGraph, loop: FakeLoop, body: dict, **config: bool) -> dict:
        self._with_both(graph, "private")
        c, _ = make_client(graph, self._config(**config))
        response = _stream(c, "private", "alice", {"query": "hi", **body})
        assert response.status_code == 200
        (call,) = loop.calls
        return call["query_info"]

    def test_on_by_default_keeps_both(self, graph, loop) -> None:
        query_info = self._run(graph, loop, {})
        assert [t["instanceId"] for t in query_info["toolsets"]] == ["inst-1"]
        assert [s["instanceId"] for s in query_info["mcpServers"]] == ["inst-m"]

    def test_actions_off_drops_toolsets_mcp_servers_and_their_credentials(self, graph, loop) -> None:
        query_info = self._run(graph, loop, {"agentCapabilities": {"actions": False}})
        assert query_info["toolsets"] == []
        assert query_info["toolsetConfigs"] == {}
        assert query_info["apiToolsetTools"] == []
        assert query_info["mcpServers"] == []
        assert query_info["mcpServerConfigs"] == {}

    def test_actions_off_wins_over_a_tool_list_that_names_them(self, graph, loop) -> None:
        query_info = self._run(graph, loop, {
            "tools": ["jira.search", "mcp_github_list_issues"], "agentCapabilities": {"actions": False},
        })
        assert query_info["toolsets"] == []
        assert query_info["mcpServers"] == []

    def test_a_toolset_switched_off_does_not_stop_the_run_for_missing_credentials(self, graph, loop) -> None:
        # Not connected: with Actions on this run would stop (`toolset_config_missing`).
        query_info = self._run(graph, loop, {"agentCapabilities": {"actions": False}}, toolset_connected=False)
        assert query_info["toolsets"] == []

    def test_switches_on_cannot_turn_on_what_the_org_switched_off(self, graph, loop) -> None:
        query_info = self._run(
            graph, loop, {"agentCapabilities": {"actions": True}}, actions=False, mcp=False,
        )
        assert query_info["toolsets"] == []
        assert query_info["mcpServers"] == []

    def test_a_tool_list_naming_tools_the_agent_lacks_adds_nothing(self, graph, loop) -> None:
        # Guessed names: another toolset instance's tool, and an MCP tool of a server this agent doesn't have.
        query_info = self._run(graph, loop, {
            "tools": ["inst-other.jira.search", "mcp_slack_post_message"],
            "agentCapabilities": {"actions": True},
        })
        assert query_info["toolsets"] == []
        assert query_info["mcpServers"] == []


class TestChatStreamProject:
    def test_the_project_its_instructions_came_from_reaches_the_run(self, graph, loop) -> None:
        c, _ = make_client(graph)
        _stream(c, "private", "alice", {"query": "hi", "projectInstructions": "Cite the Q3 report.", "projectId": "proj-1"})
        (call,) = loop.calls
        assert call["query_info"]["projectInstructions"] == "Cite the Q3 report."
        assert call["query_info"]["projectId"] == "proj-1"

    def test_a_chat_in_no_project_names_none(self, graph, loop) -> None:
        c, _ = make_client(graph)
        _stream(c, "private", "alice")
        (call,) = loop.calls
        assert call["query_info"]["projectId"] is None


class TestChatStreamKnowledge:
    def test_agent_knowledge_becomes_the_retrieval_scope(self, graph, loop) -> None:
        graph.add_node("agentKnowledge", {"_key": "k1", "connectorId": "conn-1", "type": "APP"})
        graph.add_edge("agentHasKnowledge", {"_from": f"{AGENTS}/private", "_to": "agentKnowledge/k1"})
        c, _ = make_client(graph)
        _stream(c, "private", "alice")
        (call,) = loop.calls
        # The agent's sources also bound what a tool may read by id.
        assert call["query_info"]["filters"] == {
            "apps": ["conn-1"], "kb": ["NO_KB_SELECTED"],
            "allowedApps": ["conn-1"], "allowedRecordGroups": [], "allowedRecords": [],
        }
        assert call["query_info"]["systemPrompt"] == "be brief"

    def test_internal_search_switched_off_clears_knowledge(self, graph, loop) -> None:
        graph.add_node("agentKnowledge", {"_key": "k1", "connectorId": "conn-1"})
        graph.add_edge("agentHasKnowledge", {"_from": f"{AGENTS}/private", "_to": "agentKnowledge/k1"})
        c, _ = make_client(graph)
        _stream(c, "private", "alice", {"query": "hi", "agentCapabilities": {"internalSearch": False}})
        (call,) = loop.calls
        assert call["query_info"]["knowledge"] == []
        assert call["query_info"]["filters"] == {"apps": [], "kb": ["NO_KB_SELECTED"]}

    def test_explicit_filters_keep_the_agents_other_sources(self, graph, loop) -> None:
        graph.add_node("agentKnowledge", {"_key": "k1", "connectorId": "kb-1", "type": "KB"})
        graph.add_node("agentKnowledge", {"_key": "k2", "connectorId": "conn-1"})
        for k in ("k1", "k2"):
            graph.add_edge("agentHasKnowledge", {"_from": f"{AGENTS}/private", "_to": f"agentKnowledge/{k}"})
        c, _ = make_client(graph)
        _stream(c, "private", "alice", {"query": "hi", "filters": {"apps": ["conn-1"]}, "strictScope": True})
        (call,) = loop.calls
        assert call["query_info"]["filters"]["apps"] == ["conn-1"]
        assert call["query_info"]["filters"]["strictScope"] is True
        assert {k["connectorId"] for k in call["query_info"]["knowledge"]} == {"conn-1", "kb-1"}

    @staticmethod
    def _sources(graph: InMemoryGraph, agent: str) -> None:
        """alice's own database and drive, the org's database and drive, another org's database, a collection."""
        for key, kind, scope, org, created_by in (
            ("pg-alice", "POSTGRESQL", "personal", "org-1", "u-alice"),
            ("pg-team", "POSTGRESQL", "team", "org-1", "u-alice"),
            ("pg-other-org", "POSTGRESQL", "team", "org-2", "u-mallory"),
            ("drive-alice", "DRIVE", "personal", "org-1", "u-alice"),
            ("drive-team", "DRIVE", "team", "org-1", "u-alice"),
            ("kb-1", "KB", "team", "org-1", "u-alice"),
        ):
            graph.add_node("apps", {
                "_key": key, "type": kind, "scope": scope, "orgId": org, "createdBy": created_by, "isConfigured": True,
            })
            graph.add_node("agentKnowledge", {"_key": f"k-{key}", "connectorId": key, "type": kind})
            graph.add_edge("agentHasKnowledge", {"_from": f"{AGENTS}/{agent}", "_to": f"agentKnowledge/k-{key}"})

    @staticmethod
    def _knowledge(call: dict) -> set[str]:
        return {k["connectorId"] for k in call["query_info"]["knowledge"]}

    def test_a_service_account_agent_uses_only_the_sources_shared_with_the_org(self, graph, loop) -> None:
        self._sources(graph, "sa")
        c, _ = make_client(graph)
        _stream(c, "sa", "bob")
        (call,) = loop.calls
        # The run is bob's own; the narrowing looks the sources up as the agent's knowledge identity, its creator.
        assert call["user_info"]["userId"] == "u-bob"
        assert [a[1:3] for a, _ in graph.calls_to("get_user_connector_instances")] == [("u-alice", "org-1")]
        assert self._knowledge(call) == {"pg-team", "drive-team"}
        assert sorted(call["query_info"]["filters"]["apps"]) == ["drive-team", "pg-team"]
        # The same bound limits every tool that reads a record by id (fetch_full_record and the rest).
        assert sorted(call["query_info"]["filters"]["allowedApps"]) == ["drive-team", "pg-team"]
        assert call["query_info"]["service_agent"] is True
        assert call["query_info"]["is_service_account"] is False

    @pytest.mark.parametrize("body", [
        {"query": "hi", "isServiceAccount": False},
        {"query": "hi", "isServiceAccount": False, "filters": {"apps": ["pg-alice", "pg-team", "drive-alice"]}},
        {"query": "hi", "agentIsServiceAccount": False, "service_agent": False},
        {"query": "hi", "serviceAccountUserId": "u-svc", "filters": {"kb": ["kb-1"]}},
        {"query": "hi", "agent": {"isServiceAccount": False, "knowledge": [{"connectorId": "pg-alice"}]}},
    ])
    def test_a_caller_cannot_widen_a_service_agents_sources(self, graph, loop, body) -> None:
        # The narrowing reads the agent record's flags; nothing in the request turns it off or admits collections.
        self._sources(graph, "sa")
        c, _ = make_client(graph)
        _stream(c, "sa", "bob", body)
        (call,) = loop.calls
        # A selection may narrow further (to pg-team alone), never widen.
        assert "pg-team" in self._knowledge(call)
        assert self._knowledge(call) <= {"pg-team", "drive-team"}
        assert set(call["query_info"]["filters"]["apps"]) <= {"pg-team", "drive-team"}
        assert "kb-1" not in call["query_info"]["filters"].get("kb", [])
        assert call["query_info"]["service_agent"] is True

    def test_an_org_shared_agent_that_is_not_a_service_agent_is_not_narrowed(self, graph, loop) -> None:
        self._sources(graph, "shared")
        c, _ = make_client(graph)
        _stream(c, "shared", "bob", {"query": "hi", "isServiceAccount": True})
        (call,) = loop.calls
        assert call["query_info"]["service_agent"] is False
        assert {"pg-team", "drive-team", "kb-1"} <= self._knowledge(call)
        assert not graph.calls_to("get_user_connector_instances")

    def test_the_query_string_cannot_turn_the_narrowing_off(self, graph, loop) -> None:
        self._sources(graph, "sa")
        c, _ = make_client(graph)
        c.post(
            "/api/v1/agent/sa/chat/stream?isServiceAccount=false&service_agent=false",
            headers=as_user("bob"), json={"query": "hi"},
        )
        (call,) = loop.calls
        assert self._knowledge(call) == {"pg-team", "drive-team"}

    @pytest.mark.parametrize("stored", ["false", "0", 1])
    def test_any_truthy_stored_flag_narrows(self, graph, loop, stored) -> None:
        self._sources(graph, "sa")
        graph.nodes[AGENTS]["sa"]["isServiceAccount"] = stored
        c, _ = make_client(graph)
        _stream(c, "sa", "bob")
        (call,) = loop.calls
        assert self._knowledge(call) == {"pg-team", "drive-team"}

    def test_the_creator_is_narrowed_on_her_own_service_agent(self, graph, loop) -> None:
        self._sources(graph, "sa")
        c, _ = make_client(graph)
        _stream(c, "sa", "alice")
        (call,) = loop.calls
        assert self._knowledge(call) == {"pg-team", "drive-team"}
        assert [a[1:3] for a, _ in graph.calls_to("get_user_connector_instances")] == [("u-alice", "org-1")]

    def test_concurrent_callers_each_run_as_themselves_and_read_as_the_agent(self, graph, loop) -> None:
        self._sources(graph, "sa")
        c, _ = make_client(graph)
        callers = ["bob", "carol", "alice"] * 5
        threads = [threading.Thread(target=_stream, args=(c, "sa", who)) for who in callers]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert sorted(call["user_info"]["userId"] for call in loop.calls) == sorted(f"u-{w}" for w in callers)
        assert all(self._knowledge(call) == {"pg-team", "drive-team"} for call in loop.calls)
        looked_up = [a[1] for a, _ in graph.calls_to("get_user_connector_instances")]
        assert looked_up == ["u-alice"] * len(callers)
        assert all(call["query_info"]["knowledgeUserId"] == "u-alice" for call in loop.calls)

    def test_a_service_account_agent_bound_to_a_service_account_keeps_its_collections(self, graph, loop) -> None:
        graph.add_node("users", {"_key": "k-svc", "userId": "u-svc", "orgId": "org-1", "email": "svc@acme.test",
                                 "kind": "service", "isActive": True})
        graph.add_agent("sa-bound", "alice", share_with_org=True, isServiceAccount=True, serviceAccountUserId="u-svc")
        self._sources(graph, "sa-bound")
        c, _ = make_client(graph)
        _stream(c, "sa-bound", "bob")
        (call,) = loop.calls
        # The binding admits collections; the run is still the caller's own.
        assert call["user_info"]["userId"] == "u-bob"
        assert self._knowledge(call) == {"pg-team", "drive-team", "kb-1"}

    @staticmethod
    def _storage_tool(call: dict) -> StoragePatternMatch:
        """The storage tools as the turn would run them: its filters, its knowledge, its identity."""
        provider = MagicMock()
        provider.filter_accessible_virtual_record_ids = AsyncMock(return_value={})
        # The person asking, whom the turn's source bounds (a saved agent's sources) are resolved for.
        provider.get_user_by_user_id = AsyncMock(return_value={"_key": call["user_info"]["userId"]})
        tool = StoragePatternMatch({
            "org_id": "org-1", "user_id": call["user_info"]["userId"], "graph_provider": provider,
            "filters": call["query_info"]["filters"], "agent_knowledge": call["query_info"]["knowledge"],
            "config_service": resolver_ready(AsyncMock()), "logger": MagicMock(),
        })
        # Stops each command where it would open the connector's records: only the scope refuses earlier.
        tool._resolve_connector_path = AsyncMock(return_value=(None, "stopped at the records"))
        # The turn's selection scopes need a user lookup this stand-in provider cannot answer; the knowledge scope is under test.
        tool._turn_scopes = AsyncMock(return_value=[])
        return tool

    @staticmethod
    def _reaches_records(tool: StoragePatternMatch, connector_id: str) -> bool:
        """Whether the storage tools get as far as the connector's stored records."""
        asyncio.run(tool.run_command(connector_id, 'grep -r "x" .'))
        asyncio.run(tool.find_records(connector_id, 'grep -rl "x" .'))
        return tool._resolve_connector_path.await_count > 0

    def _only(self, graph: InMemoryGraph, agent: str, keys: tuple[str, ...]) -> None:
        """The agent's sources, of those `_sources` adds, are `keys` alone."""
        self._sources(graph, agent)
        for key in ("pg-alice", "pg-team", "pg-other-org", "drive-alice", "drive-team", "kb-1"):
            if key in keys:
                continue
            del graph.nodes["agentKnowledge"][f"k-{key}"]
            graph.edges["agentHasKnowledge"] = [
                e for e in graph.edges["agentHasKnowledge"] if e["_to"] != f"agentKnowledge/k-{key}"
            ]

    def test_a_service_account_agent_with_no_source_reads_no_records_through_the_storage_tools(
        self, graph, loop,
    ) -> None:
        self._only(graph, "sa", ())
        c, _ = make_client(graph)
        assert _stream(c, "sa", "bob").status_code == 200
        (call,) = loop.calls
        # The run is the person asking; an unbound agent's knowledge is read as its creator.
        assert (call["user_info"]["userId"], call["query_info"].get("knowledgeUserId")) == ("u-bob", "u-alice")
        tool = self._storage_tool(call)
        assert not self._reaches_records(tool, "drive-alice")
        assert not self._reaches_records(tool, "drive-team")

    def test_a_service_account_agent_whose_sources_were_all_left_out_reads_no_records_through_the_storage_tools(
        self, graph, loop,
    ) -> None:
        # A personal source and a collection: an unbound agent searches neither.
        self._only(graph, "sa", ("drive-alice", "kb-1"))
        c, _ = make_client(graph)
        _stream(c, "sa", "bob")
        (call,) = loop.calls
        assert self._knowledge(call) == set()
        tool = self._storage_tool(call)
        assert not self._reaches_records(tool, "drive-alice")
        asyncio.run(tool._check_accessible_vrids(["v1"]))
        scope = tool.state["graph_provider"].filter_accessible_virtual_record_ids.await_args.kwargs["scope_connector_ids"]
        assert scope is not None and "drive-alice" not in scope

    def test_a_service_account_agent_reads_its_own_sources_through_the_storage_tools_and_nothing_else(
        self, graph, loop,
    ) -> None:
        self._only(graph, "sa", ("drive-team",))
        c, _ = make_client(graph)
        _stream(c, "sa", "bob")
        (call,) = loop.calls
        assert self._reaches_records(self._storage_tool(call), "drive-team")
        assert not self._reaches_records(self._storage_tool(call), "drive-alice")

    def test_a_service_account_agent_with_internal_search_off_reads_no_records_through_the_storage_tools(
        self, graph, loop,
    ) -> None:
        self._only(graph, "sa", ("drive-team",))
        c, _ = make_client(graph)
        _stream(c, "sa", "bob", {"query": "hi", "agentCapabilities": {"internalSearch": False}})
        (call,) = loop.calls
        assert not self._reaches_records(self._storage_tool(call), "drive-alice")
        assert not self._reaches_records(self._storage_tool(call), "drive-team")

    def test_an_ordinary_agent_with_no_source_keeps_its_storage_tools_as_they_were(self, graph, loop) -> None:
        c, _ = make_client(graph)
        _stream(c, "shared", "bob")
        (call,) = loop.calls
        assert "strictScope" not in call["query_info"]["filters"]

    def test_a_project_chat_keeps_its_strict_scope_with_internal_search_off(self, graph, loop) -> None:
        c, _ = make_client(graph)
        _stream(c, "private", "alice", {
            "query": "hi", "strictScope": True, "agentCapabilities": {"internalSearch": False},
        })
        (call,) = loop.calls
        assert call["query_info"]["filters"] == {"apps": [], "kb": ["NO_KB_SELECTED"], "strictScope": True}
        assert not self._reaches_records(self._storage_tool(call), "drive-alice")

    def test_without_a_licence_an_unbound_agent_keeps_only_the_open_sources(self, graph, loop) -> None:
        self._sources(graph, "sa")
        c, _ = make_client(graph, FakeConfigService({PERMISSION_SYNC_LICENCE_KEY: {"allowed": False}}))
        assert _stream(c, "sa", "bob").status_code == 200
        (call,) = loop.calls
        assert self._knowledge(call) == {"pg-team"}
        assert call["query_info"]["filters"]["apps"] == ["pg-team"]
        tool = self._storage_tool(call)
        assert tool._out_of_scope_error("pg-team") is None
        assert tool._out_of_scope_error("drive-team") is not None

    def test_without_a_licence_an_unbound_agent_with_only_gated_sources_reads_nothing_through_the_storage_tools(
        self, graph, loop,
    ) -> None:
        self._only(graph, "sa", ("drive-team",))
        c, _ = make_client(graph, FakeConfigService({PERMISSION_SYNC_LICENCE_KEY: {"allowed": False}}))
        assert _stream(c, "sa", "bob").status_code == 200
        (call,) = loop.calls
        assert call["query_info"].get("knowledgeUserId") == "u-alice"
        assert self._knowledge(call) == set()
        tool = self._storage_tool(call)
        assert not self._reaches_records(tool, "drive-team")
        asyncio.run(tool._check_accessible_vrids(["v1"]))
        scope = tool.state["graph_provider"].filter_accessible_virtual_record_ids.await_args.kwargs["scope_connector_ids"]
        assert scope is not None and "drive-team" not in scope

    def test_without_a_licence_an_unbound_agent_with_no_source_reads_nothing_through_the_storage_tools(
        self, graph, loop,
    ) -> None:
        c, _ = make_client(graph, FakeConfigService({PERMISSION_SYNC_LICENCE_KEY: {"allowed": False}}))
        assert _stream(c, "sa", "bob").status_code == 200
        (call,) = loop.calls
        assert self._storage_tool(call)._out_of_scope_error("drive-team") is not None

    def test_without_a_licence_an_unbound_agent_reads_nothing_through_the_storage_tools_with_internal_search_off(
        self, graph, loop,
    ) -> None:
        self._sources(graph, "sa")
        c, _ = make_client(graph, FakeConfigService({PERMISSION_SYNC_LICENCE_KEY: {"allowed": False}}))
        body = {"query": "hi", "agentCapabilities": {"internalSearch": False}}
        assert _stream(c, "sa", "bob", body).status_code == 200
        (call,) = loop.calls
        assert call["query_info"].get("knowledgeUserId") == "u-alice"
        assert not self._reaches_records(self._storage_tool(call), "drive-team")

    def test_with_a_licence_an_unbound_agent_keeps_its_gated_source_in_the_storage_tools(self, graph, loop) -> None:
        self._only(graph, "sa", ("drive-team",))
        c, _ = make_client(graph)
        _stream(c, "sa", "bob")
        (call,) = loop.calls
        assert self._knowledge(call) == {"drive-team"}
        # The same check does reach the records of a source that is in scope.
        assert self._reaches_records(self._storage_tool(call), "drive-team")

    def test_without_a_licence_an_agent_bound_to_a_service_account_keeps_its_gated_sources(self, graph, loop) -> None:
        graph.add_node("users", {"_key": "k-svc", "userId": "u-svc", "orgId": "org-1", "email": "svc@acme.test",
                                 "kind": "service", "isActive": True})
        graph.add_agent("sa-bound", "alice", share_with_org=True, isServiceAccount=True, serviceAccountUserId="u-svc")
        self._sources(graph, "sa-bound")
        c, _ = make_client(graph, FakeConfigService({PERMISSION_SYNC_LICENCE_KEY: {"allowed": False}}))
        _stream(c, "sa-bound", "bob")
        (call,) = loop.calls
        assert self._knowledge(call) == {"pg-team", "drive-team", "kb-1"}

    def test_a_licence_that_cannot_be_read_keeps_only_the_open_sources_and_the_turn_goes_on(self, graph, loop) -> None:
        class Down(FakeConfigService):
            async def get_config(self, key: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
                if key == PERMISSION_SYNC_LICENCE_KEY:
                    raise RuntimeError("store down")
                return await super().get_config(key, *args, **kwargs)

        self._sources(graph, "sa")
        c, _ = make_client(graph, Down())
        assert _stream(c, "sa", "bob").status_code == 200
        (call,) = loop.calls
        assert self._knowledge(call) == {"pg-team"}
        assert self._storage_tool(call)._out_of_scope_error("drive-team") is not None

    def test_a_service_account_agent_cannot_be_pointed_at_a_personal_source(self, graph, loop) -> None:
        self._sources(graph, "sa")
        c, _ = make_client(graph)
        _stream(c, "sa", "bob", {"query": "hi", "filters": {"apps": ["pg-alice", "drive-alice"], "kb": ["kb-1"]}})
        (call,) = loop.calls
        assert call["query_info"]["filters"]["apps"] == []
        assert self._knowledge(call).isdisjoint({"pg-alice", "drive-alice", "kb-1"})

    def test_a_service_account_agent_keeps_no_connector_when_the_lookup_fails(self, graph, loop) -> None:
        self._sources(graph, "sa")
        graph.fail("get_user_connector_instances")
        c, _ = make_client(graph)
        _stream(c, "sa", "bob")
        (call,) = loop.calls
        assert self._knowledge(call) == set()

    @pytest.mark.parametrize("bound", [False, True])
    def test_a_service_account_agent_drops_a_source_whose_app_could_not_be_read(self, graph, loop, bound) -> None:
        # The graph types an entry UNKNOWN when it cannot read the app, so it may be anything.
        graph.add_node("users", {"_key": "k-svc", "userId": "u-svc", "orgId": "org-1", "email": "svc@acme.test",
                                 "kind": "service", "isActive": True})
        graph.add_agent("sa-x", "alice", share_with_org=True, isServiceAccount=True,
                        **({"serviceAccountUserId": "u-svc"} if bound else {}))
        self._sources(graph, "sa-x")
        for key in ("pg-alice", "kb-1"):
            graph.nodes["agentKnowledge"][f"k-{key}"]["type"] = "UNKNOWN"
        c, _ = make_client(graph)
        _stream(c, "sa-x", "bob")
        (call,) = loop.calls
        assert self._knowledge(call).isdisjoint({"pg-alice", "kb-1"})

    def test_an_agent_run_by_its_owner_keeps_the_owners_sources(self, graph, loop) -> None:
        self._sources(graph, "private")
        c, _ = make_client(graph)
        _stream(c, "private", "alice")
        (call,) = loop.calls
        assert {"pg-alice", "pg-team", "drive-alice", "drive-team", "kb-1"} <= self._knowledge(call)
        assert not graph.calls_to("get_user_connector_instances")

    @pytest.mark.parametrize("named", [{"modelKey": "gone", "modelName": "no-such-model"}, {"modelName": "no-such-model"}])
    def test_a_model_that_is_not_set_up_is_answered_by_the_default_not_the_agents_own(
        self, graph, loop, monkeypatch, named,
    ) -> None:
        """The Node API records the default on such a chat (`recordAnsweringModel`), so the two must agree."""
        from app.api.routes.chatbot import get_model_config

        graph.add_agent("own", "alice", models=["agents-own_own-model"])
        entries = [
            {"modelKey": "agents-own", "provider": "openai", "configuration": {"model": "own-model"}},
            {"modelKey": "org-default", "provider": "openai", "configuration": {"model": "default-model"}, "isDefault": True},
        ]
        settings = AsyncMock()
        settings.get_config.return_value = {"llm": entries}
        answered: list[str] = []

        async def llm(_config: object, key: str | None, name: str | None, *_a: object, **_k: object) -> tuple[object, dict, dict]:
            chosen, stored = await get_model_config(settings, key, name)
            answered.append(chosen["modelKey"])
            return object(), chosen, stored
        monkeypatch.setattr("app.api.routes.agent.get_llm_for_chat", llm)
        c, _ = make_client(graph)
        for body in ({"query": "hi", **named}, {"query": "hi"}):
            # A failed turn is a 200 too, with a RUN_ERROR frame.
            frames = dict(_frames(_stream(c, "own", "alice", body)))
            assert "RUN_ERROR" not in frames
            assert frames["RUN_FINISHED"]["result"]["answer"] == "42"
        assert answered == ["org-default", "agents-own"]

    def test_loop_failure_becomes_a_plain_error_frame(self, graph, monkeypatch, caplog) -> None:
        def boom(*_a: object, **_k: object) -> NoReturn:
            raise RuntimeError("socket closed by 10.0.0.7")
        monkeypatch.setattr("app.api.routes.agent.run_agent_loop_stream", boom)

        async def llm(*_a: object, **_k: object) -> tuple[object, dict, dict]:
            return object(), {}, {}
        monkeypatch.setattr("app.api.routes.agent.get_llm_for_chat", llm)
        c, _ = make_client(graph)
        with caplog.at_level(logging.INFO):
            response = _stream(c, "private", "alice", {"query": "hi", "runId": _RUN_ID})
        assert "RUN_ERROR" in response.text
        assert "10.0.0.7" not in response.text
        failed = [r for r in caplog.records if r.getMessage() == "agent_turn.failed"]
        assert [r.levelno for r in failed] == [logging.ERROR]
        assert [(e["stop_reason"], e["run_id"], e["level"]) for e in _turn_ends(caplog)] == [
            ("error", _RUN_ID, logging.INFO),
        ]
        assert not [r for r in caplog.records if "Error in chat_stream body" in r.getMessage()]

    @pytest.mark.parametrize("step", ["_resolve_turn_filters", "_knowledge_within_connection"])
    def test_a_selection_too_large_logs_one_end_line(self, graph, loop, monkeypatch, caplog, step) -> None:
        from app.modules.retrieval.selection_scope import SelectionTooLargeError

        async def too_large(*_a: object, **_k: object) -> NoReturn:
            raise SelectionTooLargeError
        monkeypatch.setattr(f"app.api.routes.agent.{step}", too_large)
        c, _ = make_client(graph)
        with caplog.at_level(logging.INFO):
            response = _stream(c, "private", "alice", {"query": "hi", "runId": _RUN_ID})

        assert "RUN_ERROR" in response.text
        assert not loop.calls
        [end] = _turn_ends(caplog)
        assert (end["stop_reason"], end["error_class"], end["run_id"]) == ("error", "bad_request", _RUN_ID)
        assert end["code"].startswith("selection")

    def test_no_model_configured_is_reported_as_such(self, graph, monkeypatch) -> None:
        async def none(*_a: object, **_k: object) -> None:
            return None
        monkeypatch.setattr("app.api.routes.agent.get_llm_for_chat", none)
        c, _ = make_client(graph)
        response = _stream(c, "private", "alice")
        assert "RUN_ERROR" in response.text


class TestNonStreamingChat:
    """`POST /{agent_id}/chat` drains `chat_stream`, which always speaks AG-UI."""

    def test_answer_is_returned(self, graph, loop) -> None:
        c, _ = make_client(graph)
        response = c.post("/api/v1/agent/private/chat", headers=as_user("alice"), json={"query": "hi"})
        assert response.status_code == 200
        assert response.json() == {"answer": "42", "citations": []}

    def test_nested_run_finishing_first_does_not_hide_the_answer(self, graph, loop) -> None:
        from app.agents.agent_loop.protocol.agui import AGUIEventType, frame

        child_finished = frame(
            AGUIEventType.RUN_FINISHED, runId="child", parentRunId="run-1",
            result={"answer": "child answer"},
        )
        loop.frames = loop.frames + _sse([child_finished])
        c, _ = make_client(graph)
        response = c.post("/api/v1/agent/private/chat", headers=as_user("alice"), json={"query": "hi"})
        assert response.status_code == 200
        assert response.json() == {"answer": "42", "citations": []}

    def test_recovered_sub_agent_failure_keeps_the_answer(self, graph, loop) -> None:
        # AGUIEventEmitter sends RUN_ERROR only for a child run; AgentTool hands the
        # failure back to the parent as a tool result and the parent still answers.
        from app.agents.agent_loop.protocol.agui import AGUIEventType, frame

        child_error = frame(
            AGUIEventType.RUN_ERROR, runId="child", parentRunId="run-1",
            message="sub-agent failed", code="agent_error",
        )
        loop.frames = _sse([child_error]) + loop.frames
        c, _ = make_client(graph)
        response = c.post("/api/v1/agent/private/chat", headers=as_user("alice"), json={"query": "hi"})
        assert response.status_code == 200
        assert response.json() == {"answer": "42", "citations": []}

    def test_root_run_error_after_finishing_is_still_an_error(self, graph, loop) -> None:
        loop.frames = loop.frames + _sse(
            AGUI_FORMATTER.error(_CTX, message="The answer could not be saved. Try again.", code="stream_error")
        )
        c, _ = make_client(graph)
        response = c.post("/api/v1/agent/private/chat", headers=as_user("alice"), json={"query": "hi"})
        assert response.status_code == 500
        assert response.json()["message"] == "The answer could not be saved. Try again."

    def test_run_error_is_returned_as_an_error(self, graph, loop) -> None:
        loop.frames = _sse(AGUI_FORMATTER.error(_CTX, message="The model is busy. Try again shortly.", code="rate_limit"))
        c, _ = make_client(graph)
        response = c.post("/api/v1/agent/private/chat", headers=as_user("alice"), json={"query": "hi"})
        assert response.status_code == 429
        assert response.json()["message"] == "The model is busy. Try again shortly."

    def test_missing_credentials_reach_the_caller_with_the_next_step(self, graph, loop) -> None:
        graph.add_node("agentToolsets", {"_key": "ts", "name": "jira", "displayName": "Jira", "instanceId": "inst-1"})
        graph.add_edge("agentHasToolset", {"_from": f"{AGENTS}/private", "_to": "agentToolsets/ts"})
        c, _ = make_client(graph)
        response = c.post("/api/v1/agent/private/chat", headers=as_user("alice"), json={"query": "hi"})
        assert response.status_code == 424
        assert "Workspace → Actions" in response.json()["message"]

    @pytest.mark.usefixtures("agents_run_as_the_caller")
    def test_a_service_agent_missing_the_callers_credentials_reaches_them_with_the_tools(self, graph, loop) -> None:
        graph.add_node("agentToolsets", {"_key": "ts", "name": "jira", "displayName": "Jira", "instanceId": "inst-1"})
        graph.add_edge("agentHasToolset", {"_from": f"{AGENTS}/sa", "_to": "agentToolsets/ts"})
        c, _ = make_client(graph)
        response = c.post("/api/v1/agent/sa/chat", headers=as_user("bob"), json={"query": "hi"})
        assert response.status_code == 424
        body = response.json()
        assert "Please connect your actions in Workspace → Actions" in body["message"]
        assert [i["displayName"] for i in body["details"]["items"]] == ["Jira"]

    def test_a_service_agent_missing_its_own_credentials_reaches_the_caller_with_the_tools(self, graph, loop) -> None:
        graph.add_node("agentToolsets", {"_key": "ts", "name": "jira", "displayName": "Jira", "instanceId": "inst-1"})
        graph.add_edge("agentHasToolset", {"_from": f"{AGENTS}/sa", "_to": "agentToolsets/ts"})
        # The caller's own connection is never borrowed: the agent's credentials are what is missing.
        c, _ = make_client(graph, FakeConfigService({"/services/toolsets/inst-1/u-bob": {"isAuthenticated": True}}))
        response = c.post("/api/v1/agent/sa/chat", headers=as_user("bob"), json={"query": "hi"})
        assert response.status_code == 424
        body = response.json()
        assert "Agent Builder" in body["message"]
        assert [i["displayName"] for i in body["details"]["items"]] == ["Jira"]
        assert not loop.calls

    def test_agent_outside_reach_is_not_found(self, graph, loop) -> None:
        c, _ = make_client(graph)
        response = c.post("/api/v1/agent/private/chat", headers=as_user("bob"), json={"query": "hi"})
        assert response.status_code == 404

    def test_a_disconnected_caller_closes_the_agent_loop(self, graph, loop, monkeypatch) -> None:
        """The collector stops on disconnect; `aclosing` in `chat_stream` must then close
        the loop's generator at once, so its producer task is cancelled rather than left
        running until garbage collection."""
        closed: list[bool] = []
        # Held like a traceback or reference cycle would hold it: without an explicit
        # close, garbage collection never gets the chance to finalize the generator.
        live: list[object] = []

        def loop_that_records_close(*_a: object, **_k: object) -> AsyncIterator[str]:
            async def gen() -> AsyncIterator[str]:
                try:
                    for _ in range(1000):
                        yield ": keep-alive\n\n"
                finally:
                    closed.append(True)
            stream = gen()
            live.append(stream)
            return stream

        async def disconnected(self) -> bool:  # noqa: ANN001 - patched Request method
            return True

        from app.api.routes import agent as agent_routes

        collect = agent_routes.collect_stream_outcome
        closed_when_collected: list[bool] = []

        async def collect_and_check(*args: object, **kwargs: object):  # noqa: ANN202
            outcome = await collect(*args, **kwargs)
            # Checked inside the request: TestClient's loop shutdown would close
            # every live async generator afterwards and hide a missing close.
            closed_when_collected.append(bool(closed))
            return outcome

        monkeypatch.setattr("app.api.routes.agent.run_agent_loop_stream", loop_that_records_close)
        monkeypatch.setattr("app.api.routes.agent.collect_stream_outcome", collect_and_check)
        monkeypatch.setattr("starlette.requests.Request.is_disconnected", disconnected)
        c, _ = make_client(graph)

        response = c.post("/api/v1/agent/private/chat", headers=as_user("alice"), json={"query": "hi"})

        assert response.status_code == 499
        assert closed_when_collected == [True]


class TestChatStreamCodeVectorScope:
    """``codeVectorScope`` reaches the agent loop's turn dict (where the prefetch and the search tools read it)."""

    @pytest.mark.parametrize("scope", ["summary", "units", None])
    def test_the_flag_is_in_the_turn_dict(self, graph, loop, monkeypatch, scope) -> None:
        monkeypatch.setattr("app.api.routes.agent.symbol_units_marked", AsyncMock(return_value=True))
        c, _ = make_client(graph)
        body: dict[str, Any] = {"query": "hi", **({"codeVectorScope": scope} if scope else {})}
        _stream(c, "private", "alice", body)
        (call,) = loop.calls
        assert call["query_info"]["codeVectorScope"] == scope

    def test_summary_before_the_symbol_points_are_marked_ends_the_turn_with_the_coded_error_frame(self, graph, loop, monkeypatch) -> None:
        """What the OpenAPI text says: an error frame whose code is ``code_vector_scope_not_ready``; the model is not called."""
        monkeypatch.setattr("app.api.routes.agent.symbol_units_marked", AsyncMock(return_value=False))
        c, _ = make_client(graph)
        response = _stream(c, "private", "alice", {"query": "hi", "codeVectorScope": "summary"})

        assert "RUN_ERROR" in response.text and "code_vector_scope_not_ready" in response.text
        assert not loop.calls

    @pytest.mark.parametrize("scope", ["units", None])
    def test_units_is_not_held_back_by_the_marker(self, graph, loop, monkeypatch, scope) -> None:
        marked = AsyncMock(return_value=False)
        monkeypatch.setattr("app.api.routes.agent.symbol_units_marked", marked)
        c, _ = make_client(graph)
        _stream(c, "private", "alice", {"query": "hi", **({"codeVectorScope": scope} if scope else {})})
        assert len(loop.calls) == 1
