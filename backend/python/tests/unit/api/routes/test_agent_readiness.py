"""`GET /agent/{id}/readiness` and `compute_agent_readiness`, driven through the real route."""

from __future__ import annotations

import logging

import pytest

from app.agents.constants.toolset_constants import (
    get_toolset_config_path,
    get_toolset_personal_owner_path,
)
from app.harness.credentials.tool_credentials import toolset_reference
from app.modules.agents.readiness import compute_agent_readiness
from tests.support.agent_routes import (
    FakeConfigService,
    InMemoryGraph,
    as_user,
    make_client,
)
from tests.support.log_capture import failure_line

TOOLSETS = "agentToolsets"
HAS_TOOLSET = "agentHasToolset"


def _graph_with_toolsets() -> InMemoryGraph:
    graph = InMemoryGraph()
    graph.add_agent("a1", "alice", share_with_org=True)
    for key, name in (("ts-x", "Slack"), ("ts-y", "Gmail")):
        graph.add_node(TOOLSETS, {"_key": key, "instanceId": f"inst-{key}", "name": name.lower(), "instanceName": name})
        graph.add_edge(HAS_TOOLSET, {"_from": "agentInstances/a1", "_to": f"{TOOLSETS}/{key}"})
    return graph


def _graph_with_a_service_agent() -> InMemoryGraph:
    graph = InMemoryGraph()
    graph.add_agent("sa", "alice", share_with_org=True, isServiceAccount=True)
    graph.add_node(TOOLSETS, {"_key": "ts-x", "instanceId": "inst-ts-x", "name": "slack", "instanceName": "Slack"})
    graph.add_edge(HAS_TOOLSET, {"_from": "agentInstances/sa", "_to": f"{TOOLSETS}/ts-x"})
    return graph


def _config(user_id: str, **by_instance: dict) -> FakeConfigService:
    return FakeConfigService({get_toolset_config_path(i, user_id): c for i, c in by_instance.items()})


class TestReadinessRoute:
    def test_reports_the_toolset_the_caller_has_not_configured(self) -> None:
        config = _config("u-bob", **{"inst-ts-x": {"isAuthenticated": True, "token": "s3cret"}})
        client, _ = make_client(_graph_with_toolsets(), config)
        response = client.get("/api/v1/agent/a1/readiness", headers=as_user("bob"))
        assert response.status_code == 200
        # The agent still runs, without Gmail.
        assert response.json() == {
            "canSend": True,
            "missingToolsets": ["Gmail"],
            "unauthenticatedToolsets": [],
            "serviceAccount": False,
            "unavailableTools": [{
                "kind": "toolset", "instanceId": "inst-ts-y", "displayName": "Gmail", "name": "gmail",
                "problem": "not_configured", "authMode": None, "sharedCredential": False, "userCanConnect": True,
                "scope": "org",
            }],
        }
        assert "s3cret" not in response.text

    def test_configured_but_unauthenticated_is_not_ready(self) -> None:
        config = _config(
            "u-bob",
            **{"inst-ts-x": {"isAuthenticated": True}, "inst-ts-y": {"isAuthenticated": False}},
        )
        client, _ = make_client(_graph_with_toolsets(), config)
        body = client.get("/api/v1/agent/a1/readiness", headers=as_user("bob")).json()
        assert body["canSend"] is True
        assert body["unauthenticatedToolsets"] == ["Gmail"]
        assert [(i["instanceId"], i["problem"]) for i in body["unavailableTools"]] == [("inst-ts-y", "not_authenticated")]

    def test_ready_when_every_toolset_is_authenticated(self) -> None:
        config = _config(
            "u-bob",
            **{"inst-ts-x": {"isAuthenticated": True}, "inst-ts-y": {"isAuthenticated": True}},
        )
        client, _ = make_client(_graph_with_toolsets(), config)
        body = client.get("/api/v1/agent/a1/readiness", headers=as_user("bob")).json()
        assert body == {
            "canSend": True, "missingToolsets": [], "unauthenticatedToolsets": [],
            "serviceAccount": False, "unavailableTools": [],
        }

    def test_the_owners_credentials_never_make_a_colleague_ready(self) -> None:
        config = _config("u-alice", **{"inst-ts-x": {"isAuthenticated": True}, "inst-ts-y": {"isAuthenticated": True}})
        client, _ = make_client(_graph_with_toolsets(), config)
        body = client.get("/api/v1/agent/a1/readiness", headers=as_user("bob")).json()
        assert body["missingToolsets"] == ["Slack", "Gmail"]

    @pytest.mark.usefixtures("agents_run_as_the_caller")
    def test_a_service_agent_cannot_send_until_the_caller_connects_its_tools(self) -> None:
        graph = InMemoryGraph()
        graph.add_agent("sa", "alice", share_with_org=True, isServiceAccount=True)
        graph.add_node(TOOLSETS, {"_key": "ts-x", "instanceId": "inst-ts-x", "name": "slack", "instanceName": "Slack"})
        graph.add_edge(HAS_TOOLSET, {"_from": "agentInstances/sa", "_to": f"{TOOLSETS}/ts-x"})
        # A credential kept under the agent's key never counts for anyone.
        client, _ = make_client(graph, _config("sa", **{"inst-ts-x": {"isAuthenticated": True}}))
        body = client.get("/api/v1/agent/sa/readiness", headers=as_user("bob")).json()
        assert body["canSend"] is False
        assert body["serviceAccount"] is False
        (item,) = body["unavailableTools"]
        assert item["displayName"] == "Slack" and item["userCanConnect"] is True

    @pytest.mark.usefixtures("agents_run_as_the_caller")
    def test_a_service_agent_is_ready_on_the_callers_own_connection(self) -> None:
        graph = InMemoryGraph()
        graph.add_agent("sa", "alice", share_with_org=True, isServiceAccount=True)
        graph.add_node(TOOLSETS, {"_key": "ts-x", "instanceId": "inst-ts-x", "name": "slack", "instanceName": "Slack"})
        graph.add_edge(HAS_TOOLSET, {"_from": "agentInstances/sa", "_to": f"{TOOLSETS}/ts-x"})
        client, _ = make_client(graph, _config("u-bob", **{"inst-ts-x": {"isAuthenticated": True}}))
        body = client.get("/api/v1/agent/sa/readiness", headers=as_user("bob")).json()
        assert body["canSend"] is True
        assert body["unavailableTools"] == []

    @pytest.mark.usefixtures("default_caller_policy")
    def test_a_service_agent_cannot_send_until_its_own_credentials_are_set_up(self) -> None:
        """The base caller policy keeps a service-account agent's own access: the credentials kept for it."""
        # The caller's own connection never counts for a service agent's run.
        client, _ = make_client(_graph_with_a_service_agent(), _config("u-bob", **{"inst-ts-x": {"isAuthenticated": True}}))
        body = client.get("/api/v1/agent/sa/readiness", headers=as_user("bob")).json()
        assert body["canSend"] is False
        assert body["serviceAccount"] is True
        (item,) = body["unavailableTools"]
        assert item["displayName"] == "Slack" and item["userCanConnect"] is False

    @pytest.mark.usefixtures("default_caller_policy")
    def test_a_service_agent_is_ready_on_the_credentials_kept_for_it(self) -> None:
        client, _ = make_client(_graph_with_a_service_agent(), _config("sa", **{"inst-ts-x": {"isAuthenticated": True}}))
        body = client.get("/api/v1/agent/sa/readiness", headers=as_user("bob")).json()
        assert body["canSend"] is True
        assert body["serviceAccount"] is True
        assert body["unavailableTools"] == []

    def test_mcp_servers_are_included(self) -> None:
        from app.services.featureflag.platform_settings import PLATFORM_SETTINGS_KEY

        graph = InMemoryGraph()
        graph.add_agent("m1", "alice", share_with_org=True)
        for key, iid, name in (("ms1", "inst-gh", "GitHub"), ("ms2", "inst-ln", "Linear")):
            graph.add_node("agentMcpServers", {"_key": key, "instanceId": iid, "name": name.lower(), "displayName": name})
            graph.add_edge("agentHasMcpServer", {"_from": "agentInstances/m1", "_to": f"agentMcpServers/{key}"})
        instance = {
            "orgId": "org-1", "createdBy": "u-alice", "transport": "streamable_http",
            "url": "https://mcp.example.com/mcp", "authMode": "oauth", "useAdminAuth": False, "scope": "org",
        }
        config = FakeConfigService({
            PLATFORM_SETTINGS_KEY: {"featureFlags": {"ENABLE_MCP": True}},
            "/services/mcp/instances/inst-gh": {**instance, "_id": "inst-gh", "name": "GitHub"},
            "/services/mcp/instances/inst-ln": {**instance, "_id": "inst-ln", "name": "Linear"},
            "/services/mcp/credentials/inst-gh/u-bob": {"isAuthenticated": True, "accessToken": "s3cret"},
        })
        client, _ = make_client(graph, config)
        response = client.get("/api/v1/agent/m1/readiness", headers=as_user("bob"))
        body = response.json()
        assert body["canSend"] is True
        assert body["unavailableTools"] == [{
            "kind": "mcp", "instanceId": "inst-ln", "displayName": "Linear", "name": "linear",
            "problem": "not_authenticated", "authMode": "oauth", "sharedCredential": False, "userCanConnect": True,
            "scope": "org",
        }]
        assert "s3cret" not in response.text

    @pytest.mark.parametrize("service_account", [False, True])
    def test_a_server_the_caller_was_not_given_is_left_out_as_in_the_run(
        self, monkeypatch: pytest.MonkeyPatch, service_account: bool,
    ) -> None:
        """MCP server access by user or group: the chat leaves out a server this person wasn't given,
        so readiness neither names it nor stops a service account agent's send over it."""
        from app.services.featureflag.platform_settings import PLATFORM_SETTINGS_KEY

        graph = InMemoryGraph()
        graph.add_agent("m1", "alice", share_with_org=True, isServiceAccount=service_account)
        graph.add_node("agentMcpServers", {"_key": "ms1", "instanceId": "inst-ln", "name": "linear", "displayName": "Linear"})
        graph.add_edge("agentHasMcpServer", {"_from": "agentInstances/m1", "_to": "agentMcpServers/ms1"})
        config = FakeConfigService({
            PLATFORM_SETTINGS_KEY: {"featureFlags": {"ENABLE_MCP": True}},
            "/services/mcp/instances/inst-ln": {
                "_id": "inst-ln", "name": "Linear", "orgId": "org-1", "createdBy": "u-alice", "scope": "org",
                "transport": "streamable_http", "url": "https://mcp.example.com/mcp", "authMode": "oauth",
                "useAdminAuth": False,
            },
        })
        asked: list[tuple[list[str], str, str | None]] = []

        async def unusable(attached, _config, _org, user_id, *, agent=None):  # noqa: ANN202
            asked.append(([s["instanceId"] for s in attached], user_id, (agent or {}).get("_key")))
            return frozenset({"inst-ln"})

        monkeypatch.setattr("app.edition_config.unusable_agent_mcp_server_ids", unusable)
        client, _ = make_client(graph, config)
        response = client.get("/api/v1/agent/m1/readiness", headers=as_user("bob"))

        body = response.json()
        assert body["canSend"] is True
        assert body["unavailableTools"] == []
        assert "Linear" not in response.text
        # The agent goes with the person, for an edition that checks a service agent by its own grants.
        assert asked == [(["inst-ln"], "u-bob", "m1")]

    def test_mcp_flag_off_leaves_servers_out(self) -> None:
        from app.services.featureflag.platform_settings import PLATFORM_SETTINGS_KEY

        graph = InMemoryGraph()
        graph.add_agent("m1", "alice", share_with_org=True)
        graph.add_node("agentMcpServers", {"_key": "ms1", "instanceId": "inst-gh", "name": "github", "displayName": "GitHub"})
        graph.add_edge("agentHasMcpServer", {"_from": "agentInstances/m1", "_to": "agentMcpServers/ms1"})
        # Saved off: an absent flag means MCP is on.
        client, _ = make_client(graph, FakeConfigService({PLATFORM_SETTINGS_KEY: {"featureFlags": {"ENABLE_MCP": False}}}))
        assert client.get("/api/v1/agent/m1/readiness", headers=as_user("bob")).json()["unavailableTools"] == []

    def test_agent_without_toolsets_is_ready(self) -> None:
        graph = InMemoryGraph()
        graph.add_agent("plain", "alice")
        client, _ = make_client(graph)
        assert client.get("/api/v1/agent/plain/readiness", headers=as_user("alice")).json()["canSend"] is True

    @pytest.mark.parametrize("caller", ["bob", "mallory"])
    def test_caller_without_access_gets_404(self, caller: str) -> None:
        graph = InMemoryGraph()
        graph.add_agent("private", "alice")
        client, _ = make_client(graph)
        assert client.get("/api/v1/agent/private/readiness", headers=as_user(caller)).status_code == 404

    def test_unknown_agent_is_404(self) -> None:
        client, _ = make_client(InMemoryGraph())
        assert client.get("/api/v1/agent/nope/readiness", headers=as_user("alice")).status_code == 404

    def test_oauth_token_without_agent_execute_is_rejected(self) -> None:
        client, _ = make_client(
            _graph_with_toolsets(),
            extra_users={"app": {"userId": "u-bob", "orgId": "org-1", "isOAuth": True, "oauthScopes": ["agent:read"]}},
        )
        assert client.get("/api/v1/agent/a1/readiness", headers=as_user("app")).status_code == 403

    def test_request_without_identity_is_rejected(self) -> None:
        client, _ = make_client(_graph_with_toolsets())
        assert client.get("/api/v1/agent/a1/readiness").status_code == 401


class TestComputeAgentReadiness:
    async def test_without_its_own_access_a_service_agent_reads_the_callers_credentials(self) -> None:
        agent = {"isServiceAccount": True, "toolsets": [{"instanceId": "i1", "name": "slack"}]}
        config = FakeConfigService({
            "/services/toolsets/i1/agent-7": {"isAuthenticated": True, "token": "agent"},
            "/services/toolsets/i1/u-bob": {"isAuthenticated": True, "token": "bob"},
        })
        result = await compute_agent_readiness(agent, {"userId": "u-bob"}, config_service=config, agent_id="agent-7")
        assert result.can_send is True
        # A reference to the caller's record, resolved when the run opens it (P2.4a), never its values.
        assert result.toolset_configs == {"i1": toolset_reference("i1", "u-bob")}
        assert "toolsetConfigs" not in result.model_dump(by_alias=True)

    async def test_a_service_agent_that_keeps_its_own_access_reads_the_agent_key(self) -> None:
        agent = {"isServiceAccount": True, "toolsets": [{"instanceId": "i1", "name": "slack"}]}
        config = FakeConfigService({
            "/services/toolsets/i1/agent-7": {"isAuthenticated": True, "token": "agent"},
            "/services/toolsets/i1/u-bob": {"isAuthenticated": True, "token": "bob"},
        })
        result = await compute_agent_readiness(
            agent, {"userId": "u-bob"}, config_service=config, agent_id="agent-7", agent_credentials=True,
            prefetched_auth={"i1": {"isAuthenticated": True, "token": "bob"}},
        )
        assert result.can_send is True and result.is_service_account is True
        assert result.toolset_configs == {"i1": toolset_reference("i1", "agent-7")}

    async def test_a_normal_agent_is_never_blocked(self) -> None:
        agent = {"toolsets": [{"instanceId": "i1", "name": "gmail_app"}]}
        result = await compute_agent_readiness(
            agent, {"userId": "u-bob"}, config_service=FakeConfigService(), agent_id="a",
        )
        assert result.can_send is True and result.blocked_message is None
        assert result.configured_toolsets == []
        assert [i.display_name for i in result.unavailable_tools] == ["Gmail App"]

    async def test_blocked_message_names_a_service_agents_problem_toolsets(self) -> None:
        agent = {"isServiceAccount": True, "toolsets": [{"instanceId": "i1", "name": "gmail_app"}]}
        result = await compute_agent_readiness(
            agent, {"userId": "u-bob"}, config_service=FakeConfigService(), agent_id="a",
        )
        assert result.blocked_code == "toolset_config_missing"
        assert result.blocked_message == (
            "This agent requires the following actions to be set up — not configured: 'Gmail App'. "
            "Please connect your actions in Workspace → Actions before using this agent."
        )

    async def test_a_service_agent_that_keeps_its_own_access_names_the_agent_builder(self) -> None:
        agent = {"isServiceAccount": True, "toolsets": [{"instanceId": "i1", "name": "gmail_app"}]}
        result = await compute_agent_readiness(
            agent, {"userId": "u-bob"}, config_service=FakeConfigService(), agent_id="a", agent_credentials=True,
        )
        assert result.can_send is False
        assert result.blocked_message == (
            "This service account agent requires the following actions to be configured — not configured: "
            "'Gmail App'. Please configure the agent's action credentials in Agent Builder (key icon next to each action)."
        )

    async def test_prefetched_auth_skips_the_config_read(self) -> None:
        agent = {"toolsets": [{"instanceId": "i1", "name": "x"}]}
        result = await compute_agent_readiness(
            agent, {"userId": "u-bob"}, config_service=FakeConfigService(), agent_id="a",
            prefetched_auth={"i1": {"isAuthenticated": True}},
        )
        assert result.can_send is True

    async def test_config_read_failure_counts_as_missing(self) -> None:
        class Broken:
            async def get_config(self, *_: object, **__: object) -> None:
                raise RuntimeError("etcd down")

        agent = {"toolsets": [{"instanceId": "i1", "name": "x"}]}
        result = await compute_agent_readiness(agent, {"userId": "u-bob"}, config_service=Broken(), agent_id="a")  # type: ignore[arg-type]
        assert result.missing_toolsets == ["X"]
        assert result.toolset_configs == {}

    async def test_nothing_to_check_leaves_toolsets_untouched(self) -> None:
        result = await compute_agent_readiness({"toolsets": [{}]}, {"userId": "u"}, config_service=FakeConfigService())
        assert result.can_send is True and result.configured_toolsets is None
        assert result.configured_mcp_servers is None

    async def test_mcp_servers_are_skipped_unless_asked_for(self) -> None:
        result = await compute_agent_readiness(
            {"mcpServers": [{"instanceId": "m1"}]}, {"userId": "u"}, config_service=FakeConfigService(),
        )
        assert result.unavailable_tools == [] and result.configured_mcp_servers is None

    async def test_an_unconnected_org_action_is_one_the_caller_can_connect(self) -> None:
        """An org action the caller has not connected: a 1:1 (`stubs=False`) stops, as on main, with an
        item the caller can connect themselves (the chat's Connect button, then Try again)."""
        agent = {"toolsets": [{"instanceId": "i-org", "name": "jira"}]}
        result = await compute_agent_readiness(
            agent, {"userId": "u-bob"}, config_service=FakeConfigService(), agent_id="a", stubs=False,
        )
        assert result.can_send is False
        (item,) = result.unavailable_tools
        assert (item.scope, item.user_can_connect, item.problem) == ("org", True, "not_configured")
        assert result.blocked_message == (
            "This agent requires the following actions to be set up — not configured: 'Jira'. "
            "Please connect your actions in Workspace → Actions before using this agent."
        )

    async def test_someone_elses_personal_action_is_not_offered_to_connect(self) -> None:
        """A personal action belongs to one user and is in no one else's registry: the caller is not
        offered a Connect that cannot work, and is told who can fix it."""
        agent = {"toolsets": [{"instanceId": "i-pers", "name": "jira", "instanceName": "Jira"}]}
        config = FakeConfigService(
            {get_toolset_personal_owner_path("i-pers"): {"orgId": "org-1", "userId": "u-alice"}},
        )
        result = await compute_agent_readiness(
            agent, {"userId": "u-bob"}, config_service=config, agent_id="a", stubs=False,
        )
        assert result.can_send is False
        (item,) = result.unavailable_tools
        assert (item.scope, item.user_can_connect) == ("personal", False)
        assert item.wire()["scope"] == "personal" and item.wire()["userCanConnect"] is False
        assert result.blocked_message == (
            "This agent uses personal actions that only their owner can use — 'Jira'. "
            "Ask the agent's owner to switch them to organization actions, or to have an administrator add one."
        )

    async def test_the_message_also_names_the_actions_the_caller_can_connect(self) -> None:
        agent = {"toolsets": [
            {"instanceId": "i-pers", "name": "jira", "instanceName": "Jira"},
            {"instanceId": "i-org", "name": "slack", "instanceName": "Slack"},
        ]}
        config = FakeConfigService(
            {get_toolset_personal_owner_path("i-pers"): {"orgId": "org-1", "userId": "u-alice"}},
        )
        result = await compute_agent_readiness(
            agent, {"userId": "u-bob"}, config_service=config, agent_id="a", stubs=False,
        )
        assert [(i.display_name, i.user_can_connect) for i in result.unavailable_tools] == [
            ("Jira", False), ("Slack", True),
        ]
        assert result.blocked_message == (
            "This agent uses personal actions that only their owner can use — 'Jira'. "
            "Ask the agent's owner to switch them to organization actions, or to have an administrator add one. "
            "It also requires these actions to be set up — not configured: 'Slack'. Connect them in Workspace → Actions."
        )

    async def test_a_group_chat_runs_on_and_offers_someone_elses_personal_action_as_a_stub(self) -> None:
        """A run that offers stubs (a group chat's) still goes on; the stub is not one the caller can connect."""
        agent = {"toolsets": [{"instanceId": "i-pers", "name": "jira"}]}
        config = FakeConfigService(
            {get_toolset_personal_owner_path("i-pers"): {"orgId": "org-1", "userId": "u-alice"}},
        )
        result = await compute_agent_readiness(
            agent, {"userId": "u-bob"}, config_service=config, agent_id="a", stubs=True,
        )
        assert result.can_send is True and result.blocked_message is None
        (item,) = result.unavailable_tools
        assert (item.scope, item.user_can_connect) == ("personal", False)

    async def test_the_caller_can_connect_their_own_personal_action(self) -> None:
        agent = {"toolsets": [{"instanceId": "i-mine", "name": "jira"}]}
        config = FakeConfigService(
            {get_toolset_personal_owner_path("i-mine"): {"orgId": "org-1", "userId": "u-bob"}},
        )
        result = await compute_agent_readiness(
            agent, {"userId": "u-bob"}, config_service=config, agent_id="a", stubs=False,
        )
        (item,) = result.unavailable_tools
        assert (item.scope, item.user_can_connect) == ("personal", True)

    async def test_someone_elses_personal_mcp_server_stops_a_1_1_and_is_not_offered_to_connect(self) -> None:
        """Another user's personal MCP server never resolves for the caller (only its owner sees it), so it
        reads as not found: a 1:1 stops on it and no Connect is offered."""
        server = {"instanceId": "m-pers", "name": "github", "displayName": "GitHub"}
        config = FakeConfigService({
            "/services/mcp/user-instances/org-1/u-alice/m-pers": {
                "_id": "m-pers", "orgId": "org-1", "createdBy": "u-alice", "scope": "personal", "name": "GitHub",
                "transport": "streamable_http", "url": "https://mcp.example.com/mcp", "authMode": "oauth",
            },
        })
        result = await compute_agent_readiness(
            {"mcpServers": [server]}, {"userId": "u-bob", "orgId": "org-1"}, config_service=config, agent_id="a",
            mcp_servers=[server], stubs=False,
        )
        assert result.can_send is False
        (item,) = result.unavailable_tools
        assert (item.kind, item.problem, item.user_can_connect) == ("mcp", "not_found", False)

    async def test_an_owner_that_cannot_be_read_is_not_taken_for_an_org_action(self, caplog: pytest.LogCaptureFixture) -> None:
        """A store failure on the owner pointer must not read as "no owner": that would offer a Connect
        for what may be someone else's personal action, or send the user to an admin who can't help.
        Its scope is `unknown`, and the refusal says to try again. The store's words stay out of the log."""
        owner_path = get_toolset_personal_owner_path("i-pers")

        class OwnerUnreadable(FakeConfigService):
            async def get_config(self, key: str, *args: object, **kwargs: object) -> object:
                if key == owner_path:
                    if not kwargs.get("raise_on_error"):
                        return None  # what the store answers for a failed read unless asked to raise
                    raise ConnectionError("store down")
                return await super().get_config(key, *args, **kwargs)  # type: ignore[arg-type]

        agent = {"toolsets": [{"instanceId": "i-pers", "name": "jira", "instanceName": "Jira"}]}
        with caplog.at_level("WARNING"):
            result = await compute_agent_readiness(
                agent, {"userId": "u-bob"}, config_service=OwnerUnreadable(), agent_id="a", stubs=False,
            )
        assert result.can_send is False
        (item,) = result.unavailable_tools
        assert (item.scope, item.user_can_connect) == ("unknown", False)
        assert item.wire()["scope"] == "unknown"
        assert result.blocked_message == (
            "This agent's actions couldn't all be checked — 'Jira'. Please try again in a moment."
        )
        failure_line(caplog.records, "agent.route.failed", "unavailable", logging.WARNING, "store down")
